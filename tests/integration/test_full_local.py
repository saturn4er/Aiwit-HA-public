"""Server lifecycle and routing of the camera messages."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import errno
import socket
from unittest.mock import patch

from conftest import ENTRY_DATA, HA_IP, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications as async_get_notifications,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.aiwit.const import DOMAIN
from custom_components.aiwit.coordinator import normalize_local_properties
from custom_components.aiwit.local.manager import BlockedPorts, find_blocked_ports
from custom_components.aiwit.local.snapshot_view import DATA_SNAPSHOT_SINK

OTHER_UID = "EKDB_00000000-0000-0000-0000-000000000001"


def add_device(hass, entry, uid: str = UID) -> None:
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, uid)}
    )


async def settle(hass, seconds: float = 1) -> None:
    """Let the callbacks of the client and the debounced refresh of the coordinator run."""
    for _ in range(3):
        await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


def state(hass, platform: str, key: str, uid: str = UID) -> str | None:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{uid}_{key}")
    current = hass.states.get(entity_id) if entity_id else None
    return current.state if current else None


def callbacks() -> dict:
    return fakes.ControlServer.last().kwargs


async def test_cloud_mode_starts_no_server(hass, cloud) -> None:
    entry = make_entry()
    assert await setup(hass, entry)
    assert fakes.FakeServer.created == []
    cloud["start"].assert_called_once()
    assert entry.runtime_data.local is None


async def test_servers_get_the_settings(hass) -> None:
    assert await setup(hass, make_entry(LOCAL_OPTIONS))
    dns = fakes.DnsServer.last().kwargs
    assert set(dns["hosts"]) == {
        "api.gdxp.com",
        "britain.oss-eu-west-1.aliyuncs.com",
        "oss-eu-west-1.aliyuncs.com",
    }
    assert dns["answer_ip"] == HA_IP
    assert dns["upstream"] == "1.1.1.1"
    assert fakes.ControlServer.last().args[0] == fakes.ServerConfig(advertise_ip=HA_IP)
    assert fakes.ControlServer.last().uploads
    callbacks()["on_key"](b"key of a session")
    assert fakes.MediaReceiver.last().key == b"key of a session"
    rtsp = dict(fakes.RtspServer.last().kwargs)
    assert callable(rtsp.pop("on_demand"))
    assert rtsp == {"host": "127.0.0.1", "port": 8654, "path": "/aiwit", "audio": True}


async def test_unused_settings_of_old_entries_are_dropped(hass) -> None:
    entry = make_entry(
        {
            **LOCAL_OPTIONS,
            "upload_host": "api.gdxp.com",
            "pk": "0123456789abcdef",
            "camera_host": "api.gdxp.com",
        },
        data={**ENTRY_DATA, "upload_check": {"host": "api.gdxp.com", "result": "failed"}},
        minor_version=1,
    )
    assert await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.minor_version == 3
    assert entry.options == LOCAL_OPTIONS
    assert entry.data == ENTRY_DATA


async def test_unload_and_stop_release_the_ports(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    assert fakes.FakeServer.running_types() == fakes.ALL_SERVERS
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert fakes.FakeServer.running_types() == set()

    await hass.config_entries.async_setup(entry.entry_id)
    assert fakes.FakeServer.running_types() == fakes.ALL_SERVERS
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert fakes.FakeServer.running_types() == set()


@pytest.mark.parametrize(
    ("server", "error", "port"),
    [
        (fakes.DnsServer, PermissionError(errno.EACCES, "Permission denied"), "53/udp"),
        (fakes.ControlServer, OSError(errno.EADDRINUSE, "in use"), "8888/tcp"),
        (fakes.MediaReceiver, OSError(errno.EADDRINUSE, "in use"), "34038/udp"),
        (fakes.RtspServer, OSError(errno.EADDRINUSE, "in use"), "8654/tcp"),
    ],
)
async def test_start_failure_stops_everything_and_retries(
    hass, cloud, server, error, port
) -> None:
    fakes.FakeServer.start_error[server] = error
    entry = make_entry(LOCAL_OPTIONS)
    with patch(
        "custom_components.aiwit.local.manager.find_blocked_ports",
        return_value=BlockedPorts([port], []),
    ) as find:
        assert not await setup(hass, entry)
    assert port in find.call_args.args[0]
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert f"cannot listen on port {port}:" in entry.reason
    assert fakes.FakeServer.running_types() == set()
    cloud["start"].assert_not_called()

    fakes.FakeServer.start_error.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED


def issue(hass, key: str, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_{entry.entry_id}")


async def test_taken_port_80_leaves_the_rest_running(hass) -> None:
    fakes.FakeServer.start_error[fakes.SnapshotServer] = OSError(
        errno.EADDRINUSE, "in use"
    )
    entry = make_entry(LOCAL_OPTIONS)
    assert await setup(hass, entry)
    assert fakes.FakeServer.running_types() == fakes.ALL_SERVERS - {fakes.SnapshotServer}
    assert not fakes.ControlServer.last().uploads
    assert hass.data[DATA_SNAPSHOT_SINK]
    assert issue(hass, "port_80_busy", entry)

    fakes.FakeServer.start_error.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    assert fakes.ControlServer.last().uploads
    assert not issue(hass, "port_80_busy", entry)


async def test_reverse_proxy_on_port_80_needs_no_receiver(hass) -> None:
    await setup(hass, make_entry({**LOCAL_OPTIONS, "proxy_port_80": True}))
    assert fakes.SnapshotServer not in fakes.FakeServer.running_types()
    assert fakes.ControlServer.last().uploads
    assert hass.data[DATA_SNAPSHOT_SINK]


@pytest.mark.parametrize(
    ("found", "proxy", "reported"),
    [
        (HA_IP, False, False),
        ("192.168.1.9", False, True),
        ("192.168.1.9", True, False),
        ("47.0.0.1", True, True),
        (None, False, True),
    ],
)
async def test_storage_host_of_the_router_is_checked(
    hass, router_dns, found, proxy, reported
) -> None:
    router_dns.return_value = {found} if found else set()
    entry = make_entry({**LOCAL_OPTIONS, "dns_server": False, "proxy_port_80": proxy})
    await setup(hass, entry)
    router_dns.assert_called_once_with(hass, "britain.oss-eu-west-1.aliyuncs.com")
    assert bool(issue(hass, "storage_host", entry)) is reported
    control = fakes.ControlServer.last()
    assert control.uploads is not reported
    if reported:
        callbacks()["on_hello"](fakes.CameraHello(UID, "RING"))
        hass.data[DATA_SNAPSHOT_SINK][1](UID, dt_util.utcnow().replace(tzinfo=None), b"x")
        assert not issue(hass, "storage_host", entry)
        assert control.uploads
        await settle(hass, 901)
        router_dns.assert_called_once()
        assert not issue(hass, "storage_host", entry)


async def test_uploads_start_once_the_record_is_right(hass, router_dns) -> None:
    router_dns.return_value = {"47.0.0.1"}
    entry = make_entry({**LOCAL_OPTIONS, "dns_server": False})
    await setup(hass, entry)
    control = fakes.ControlServer.last()
    assert not control.uploads
    router_dns.return_value = {HA_IP}
    await settle(hass, 901)
    assert control.uploads
    assert not issue(hass, "storage_host", entry)


async def test_confirmed_record_is_not_checked(hass, router_dns) -> None:
    options = {**LOCAL_OPTIONS, "dns_server": False, "storage_confirmed": True}
    await setup(hass, make_entry(options))
    assert fakes.ControlServer.last().uploads
    router_dns.assert_not_called()


async def test_storage_check_ends_with_the_entry(hass, router_dns) -> None:
    router_dns.return_value = set()
    entry = make_entry({**LOCAL_OPTIONS, "dns_server": False})
    await setup(hass, entry)
    resolving = asyncio.Event()

    async def _resolve(*_args):
        resolving.set()
        await asyncio.sleep(0)
        return set()

    router_dns.side_effect = _resolve
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=901))
    await resolving.wait()
    assert await hass.config_entries.async_unload(entry.entry_id)
    calls = router_dns.call_count
    await settle(hass, 2000)
    assert router_dns.call_count == calls
    assert not issue(hass, "storage_host", entry)


async def test_port_80_without_the_right_to_open_it(hass) -> None:
    fakes.FakeServer.start_error[fakes.SnapshotServer] = PermissionError(
        errno.EACCES, "denied"
    )
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    assert issue(hass, "port_80_forbidden", entry)
    assert not issue(hass, "port_80_busy", entry)


@pytest.mark.parametrize("known", [False, True])
async def test_pairing_a_camera_of_the_account_gives_it_a_live_view(hass, known) -> None:
    entry = make_entry(LOCAL_OPTIONS, data={**ENTRY_DATA, "local_udid": None})
    await setup(hass, entry)
    client = entry.runtime_data.client
    uids = (UID, OTHER_UID) if known else (OTHER_UID,)
    client.known_devices.extend(uids)
    client.on_connected()
    await settle(hass)
    assert state(hass, "camera", "camera") is None
    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as reload:
        callbacks()["on_hello"](fakes.CameraHello(UID, None))
        await settle(hass)
    assert reload.call_count == int(known)
    assert callbacks()["expected_uid"] == (UID if known else None)
    assert state(hass, "camera", "camera") == "idle"
    assert er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, f"{UID}_reachable")


def test_find_blocked_ports(socket_enabled) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as taken:
        taken.bind(("0.0.0.0", 0))
        port = taken.getsockname()[1]
        found = find_blocked_ports([f"{port}/udp", f"{port}/tcp"])
        assert found == BlockedPorts([f"{port}/udp"], [])
    with patch("socket.socket.bind", side_effect=PermissionError(errno.EACCES, "no")):
        assert find_blocked_ports(["80/tcp"]) == BlockedPorts([], ["80/tcp"])


async def test_one_entry_at_a_time(hass) -> None:
    first = make_entry(LOCAL_OPTIONS)
    second = make_entry(LOCAL_OPTIONS, unique_id="other@example.com")
    await setup(hass, first)
    assert not await setup(hass, second)
    assert second.state is ConfigEntryState.SETUP_RETRY
    assert fakes.FakeServer.running_types() == fakes.ALL_SERVERS

    await hass.config_entries.async_unload(first.entry_id)
    await hass.config_entries.async_reload(second.entry_id)
    assert second.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("wakeup_type", "key", "event_type"),
    [("RING", "ring", "ring"), ("PIR", "motion", "pir")],
)
async def test_wakeup_becomes_event(hass, cloud, wakeup_type, key, event_type) -> None:
    events = async_capture_events(hass, "aiwit_event")
    await setup(hass, make_entry(LOCAL_OPTIONS))
    callbacks()["on_hello"](fakes.CameraHello(UID, wakeup_type, "1.2.3", "00:00"))
    await settle(hass)

    assert [e.data["event_type"] for e in events] == [event_type]
    assert events[0].data["device_udid"] == UID
    assert state(hass, "binary_sensor", key) == "on"
    assert state(hass, "binary_sensor", "online") == "on"
    assert state(hass, "sensor", "firmware") == "1.2.3"

    await settle(hass, 60)
    assert state(hass, "binary_sensor", key) == "off"
    cloud["thumbnail"].assert_not_called()


async def test_other_wakeup_only_brings_the_camera_online(hass) -> None:
    events = async_capture_events(hass, "aiwit_event")
    await setup(hass, make_entry(LOCAL_OPTIONS))
    callbacks()["on_hello"](fakes.CameraHello(UID, "WIFI"))
    await settle(hass)
    assert events == []
    assert state(hass, "binary_sensor", "online") == "on"


async def test_telemetry_and_disconnect(hass) -> None:
    await setup(hass, make_entry(LOCAL_OPTIONS))
    callbacks()["on_hello"](fakes.CameraHello(UID, None))
    callbacks()["on_properties"](
        UID, {"wifi": -62, "battery_level": 0x0264, "PIR": 256, "ring_volume": 55}
    )
    await settle(hass)
    assert state(hass, "sensor", "rssi") == "-62"
    assert state(hass, "sensor", "battery") == "100"
    assert state(hass, "binary_sensor", "charging") == "on"
    assert state(hass, "number", "motion_delay") == "1"
    assert state(hass, "switch", "motion_detection") == "on"
    assert state(hass, "number", "ring_volume_setting") == "55"

    callbacks()["on_disconnect"](UID)
    await settle(hass)
    assert state(hass, "binary_sensor", "online") == "off"
    assert state(hass, "sensor", "battery") == "100"


async def test_cloud_does_not_override_the_local_state(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    client = entry.runtime_data.client
    callbacks()["on_hello"](fakes.CameraHello(UID, None, raw={"battery_level": 80}))
    client.known_devices.append(UID)
    client.on_device_info(UID, {"battery_percent": 10})
    client.on_disconnected()
    await settle(hass)
    assert state(hass, "binary_sensor", "online") == "on"
    assert state(hass, "sensor", "battery") == "80"

    callbacks()["on_disconnect"](UID)
    client.on_connected()
    client.on_state(UID, {"state": 1})
    await settle(hass)
    assert state(hass, "binary_sensor", "online") == "off"


async def test_thumbnail_is_never_fetched_for_the_local_camera(hass, cloud) -> None:
    entry = make_entry(LOCAL_OPTIONS, data={**ENTRY_DATA, "local_udid": UID})
    await setup(hass, entry)
    client = entry.runtime_data.client
    client.on_ring(UID, {})
    client.on_pir(OTHER_UID, {})
    with (
        patch("custom_components.aiwit.coordinator.THUMBNAIL_FETCH_DELAY", 0),
        patch("custom_components.aiwit.coordinator.THUMBNAIL_RETRY_DELAY", 0),
    ):
        await settle(hass)
    assert {call.args[0] for call in cloud["thumbnail"].call_args_list} == {OTHER_UID}


@pytest.mark.parametrize("value", [float("inf"), float("nan"), "x", None, [], 1e300])
@pytest.mark.parametrize(
    "key", ["battery_level", "rssi", "wifi", "PIR", "nn_sens", "nn_label", "ring_volume"]
)
async def test_bad_property_never_costs_the_ring(hass, key, value) -> None:
    events = async_capture_events(hass, "aiwit_event")
    await setup(hass, make_entry(LOCAL_OPTIONS))
    callbacks()["on_hello"](fakes.CameraHello(UID, "RING", raw={key: value}))
    callbacks()["on_properties"](UID, {key: value, "ssid": "home"})
    await settle(hass)
    assert [e.data["event_type"] for e in events] == ["ring"]
    assert state(hass, "binary_sensor", "ring") == "on"
    assert state(hass, "sensor", "ssid") == "home"


async def test_ring_is_handled_before_the_properties(hass) -> None:
    events = async_capture_events(hass, "aiwit_event")
    await setup(hass, make_entry(LOCAL_OPTIONS))
    with (
        patch(
            "custom_components.aiwit.coordinator.normalize_local_properties",
            side_effect=ValueError,
        ),
        pytest.raises(ValueError),
    ):
        callbacks()["on_hello"](fakes.CameraHello(UID, "RING"))
    await settle(hass)
    assert [e.data["event_type"] for e in events] == ["ring"]
    assert state(hass, "binary_sensor", "ring") == "on"


async def test_idle_coordinator_pushes_nothing(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    await settle(hass)
    coordinator = entry.runtime_data.coordinator
    with patch.object(coordinator, "async_set_updated_data") as push:
        for seconds in range(2, 6):
            await settle(hass, seconds)
    push.assert_not_called()


async def test_first_camera_is_paired_and_stored(hass) -> None:
    notifications = async_get_notifications(hass)
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    assert callbacks()["expected_uid"] is None
    callbacks()["on_hello"](fakes.CameraHello(UID, None))
    assert entry.data["local_udid"] == UID
    await hass.async_block_till_done()
    assert [UID in n["message"] for n in notifications.values()] == [True]

    await hass.config_entries.async_reload(entry.entry_id)
    assert callbacks()["expected_uid"] == UID
    callbacks()["on_hello"](fakes.CameraHello(OTHER_UID, "RING"))
    assert entry.data["local_udid"] == UID


@pytest.mark.parametrize("count", [1, 2])
async def test_only_camera_of_the_account_is_expected(hass, count) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    entry.add_to_hass(hass)
    for uid in (UID, OTHER_UID)[:count]:
        add_device(hass, entry, uid)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert callbacks()["expected_uid"] == (UID if count == 1 else None)
    callbacks()["on_hello"](fakes.CameraHello(UID, None))
    assert entry.data["local_udid"] == UID
    await hass.async_block_till_done()
    assert len(async_get_notifications(hass)) == count - 1


async def test_forgotten_camera_is_not_expected_again(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS, data={**ENTRY_DATA, "local_udid": None})
    entry.add_to_hass(hass)
    add_device(hass, entry)
    await hass.config_entries.async_setup(entry.entry_id)
    assert callbacks()["expected_uid"] is None
    callbacks()["on_hello"](fakes.CameraHello(OTHER_UID, None))
    assert entry.data["local_udid"] == OTHER_UID


async def test_entry_without_a_client_drops_the_cloud_entities(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS, data={"local_udid": UID})
    other = make_entry()
    entry.add_to_hass(hass)
    other.add_to_hass(hass)
    registry = er.async_get(hass)
    domains = {"button", "select"}
    for domain in domains:
        for owner, uid in ((entry, UID), (other, OTHER_UID)):
            registry.async_get_or_create(
                domain, DOMAIN, f"{uid}_refresh", config_entry=owner
            )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    def _domains(owner) -> set[str]:
        entities = er.async_entries_for_config_entry(registry, owner.entry_id)
        return {entity.domain for entity in entities}

    assert _domains(entry) == {"binary_sensor", "sensor", "camera", "number", "image", "event", "switch", "button"}
    assert registry.async_get_entity_id("button", DOMAIN, f"{UID}_refresh") is None
    assert _domains(other) >= domains


async def test_dns_server_is_optional(hass) -> None:
    await setup(hass, make_entry({**LOCAL_OPTIONS, "dns_server": False}))
    assert fakes.FakeServer.running_types() == fakes.ALL_SERVERS - {fakes.DnsServer}


async def test_second_camera_is_ignored(hass, caplog) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    callbacks()["on_hello"](fakes.CameraHello(UID, None))
    callbacks()["on_hello"](fakes.CameraHello(OTHER_UID, "RING"))
    callbacks()["on_properties"](OTHER_UID, {"battery_level": 5})
    callbacks()["on_disconnect"](OTHER_UID)
    await settle(hass)
    assert set(entry.runtime_data.coordinator.devices) == {UID}
    assert "one camera only" in caplog.text


async def test_camera_known_only_locally_survives_a_restart(hass, cloud) -> None:
    """No client keys and no cloud at all."""
    data = {**ENTRY_DATA, "login_sign_key": "", "socket_key": ""}
    entry = make_entry(LOCAL_OPTIONS, data=data)
    assert await setup(hass, entry)
    cloud["start"].assert_not_called()
    callbacks()["on_hello"](fakes.CameraHello(UID, None))
    await settle(hass)
    assert entry.data["local_udid"] == UID

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, "binary_sensor", "online") == "off"
    assert state(hass, "binary_sensor", "ring") == "off"
    assert state(hass, "camera", "camera") == "idle"


def test_normalize_accepts_the_category_list() -> None:
    assert normalize_local_properties(
        {
            "what": 1,
            "properties": [
                {"category": "wifi", "value": -70},
                {"category": "battery_level", "value": 255},
                {"category": "PIR", "value": "bad"},
                "bad",
            ],
        }
    ) == {"what": 1, "rssi": -70, "battery_percent": None, "battery_charging": False}

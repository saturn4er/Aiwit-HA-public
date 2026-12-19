"""Entities, devices, stored pictures, diagnostics and repair issues."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import errno
import json
from pathlib import Path
from unittest.mock import patch

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)
from test_full_local import callbacks, issue, settle, state

from custom_components.aiwit.const import DOMAIN
from custom_components.aiwit.diagnostics import async_get_config_entry_diagnostics
from custom_components.aiwit.local.manager import BlockedPorts
from custom_components.aiwit.picture_store import (
    HISTORY_SIZE,
    THUMBNAIL_HISTORY_SIZE,
    PictureStore,
)

MAC = "02:00:00:00:00:01"
WHEN = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
PAIRED = {**ENTRY_DATA, "local_udid": UID}


def entity_id(hass, platform: str, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{UID}_{key}")


@pytest.mark.parametrize(
    ("kind", "key", "event_type"),
    [("RING", "doorbell", "ring"), ("PIR", "motion_event", "motion")],
)
async def test_event_entity_fires_once_per_event(hass, kind, key, event_type) -> None:
    await setup(hass, make_entry(LOCAL_OPTIONS))
    hello = fakes.CameraHello(UID, kind)
    callbacks()["on_hello"](hello)
    callbacks()["on_hello"](hello)
    await settle(hass)
    first = hass.states.get(entity_id(hass, "event", key))
    assert first.attributes["event_type"] == event_type
    assert first.attributes["device_class"] == key.removesuffix("_event")
    other = {"doorbell": "motion_event", "motion_event": "doorbell"}[key]
    assert state(hass, "event", other) == "unknown"

    with patch(
        "custom_components.aiwit.coordinator.datetime", wraps=datetime
    ) as clock:
        clock.now.return_value = datetime.now(UTC) + timedelta(seconds=30)
        callbacks()["on_hello"](hello)
    assert hass.states.get(entity_id(hass, "event", key)).state != first.state


async def test_device_gets_the_details_of_the_camera(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    callbacks()["on_hello"](
        fakes.CameraHello(UID, None, "355", "020000000001", raw={"category": "DBV5"})
    )
    await settle(hass)
    registry = dr.async_get(hass)
    (device,) = dr.async_entries_for_config_entry(registry, entry.entry_id)
    assert (device.model, device.sw_version, device.serial_number) == ("DBV5", "3.5.5", UID)
    assert device.connections == {(dr.CONNECTION_NETWORK_MAC, MAC)}

    callbacks()["on_properties"](UID, {"firmware_ver": "3.5.6"})
    await settle(hass)
    device = registry.async_get(device.id)
    assert (device.model, device.sw_version) == ("DBV5", "3.5.6")


async def test_address_of_the_camera_joins_the_other_connections(hass, caplog) -> None:
    entry = make_entry(LOCAL_OPTIONS, data=PAIRED)
    await setup(hass, entry)
    other = (dr.CONNECTION_BLUETOOTH, "02:00:00:00:00:02")
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, UID)}, connections={other}
    )
    callbacks()["on_hello"](fakes.CameraHello(UID, None, "355", "020000000001"))
    await settle(hass)
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.connections == {other, (dr.CONNECTION_NETWORK_MAC, MAC)}
    assert "device_registry" not in caplog.text


async def test_last_values_survive_a_restart(hass) -> None:
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(f"sensor.aiwit_00000000_{name}", str(value)),
                {"native_value": value, "native_unit_of_measurement": unit},
            )
            for name, value, unit in (("battery", 77, "%"), ("firmware", "3.5.5", None))
        ],
    )
    registry = er.async_get(hass)
    for name in ("battery", "firmware"):
        registry.async_get_or_create(
            "sensor", DOMAIN, f"{UID}_{name}", suggested_object_id=f"aiwit_00000000_{name}"
        )
    await setup(hass, make_entry(LOCAL_OPTIONS, data=PAIRED))
    assert state(hass, "sensor", "battery") == "77"
    assert state(hass, "sensor", "firmware") == "3.5.5"
    callbacks()["on_hello"](fakes.CameraHello(UID, None, raw={"battery_level": 60}))
    await settle(hass)
    assert state(hass, "sensor", "battery") == "60"


async def test_last_picture_survives_a_restart(hass, picture_folder) -> None:
    store = PictureStore(hass, None)
    await store.async_save_event(UID, "pir", WHEN - timedelta(hours=1), b"older")
    await store.async_save_event(UID, "ring", WHEN, b"latest")
    entry = make_entry(LOCAL_OPTIONS, data=PAIRED)
    await setup(hass, entry)
    await settle(hass)
    image = hass.states.get(entity_id(hass, "image", "last_event_image"))
    assert image.state == WHEN.isoformat()
    assert image.attributes["event_type"] == "ring"
    assert entry.runtime_data.coordinator.devices[UID].image_bytes == b"latest"


async def test_history_is_short_and_leaves_other_files_alone(
    hass, picture_folder
) -> None:
    store = PictureStore(hass, None)
    path, url = await store.async_save_thumbnail(UID, "x/20260101120000.ts2", b"clip")
    assert (Path(path).parent, url) == (picture_folder, None)
    for minute in range(HISTORY_SIZE + 3):
        await store.async_save_event(UID, "ring", WHEN + timedelta(minutes=minute), b"j")
    names = sorted(file.name for file in picture_folder.iterdir())
    assert len(names) == HISTORY_SIZE + 2
    assert "000000000000_20260101120000.jpg" in names
    assert "000000000000_20260102T030405Z_ring.jpg" not in names
    assert "000000000000_last.jpg" in names


async def test_folder_below_www_has_a_url(hass, tmp_path) -> None:
    with patch.object(hass.config, "config_dir", str(tmp_path)):
        store = PictureStore(hass, str(tmp_path / "www" / "bell"))
        _, url = await store.async_save_event(UID, "ring", WHEN, b"jpeg")
    assert url == "/local/bell/000000000000_last.jpg"


@pytest.mark.parametrize("folder", [None, "/media/thumbs"])
async def test_old_entries_leave_the_public_folder(
    hass, tmp_path, picture_folder, folder
) -> None:
    public = tmp_path / "www" / "aiwit"
    public.mkdir(parents=True)
    (public / "x_last.jpg").write_bytes(b"jpeg")
    options = {"thumbnail_path": folder} if folder else {"thumbnail_path": ""}
    entry = make_entry(options, minor_version=2)
    entry.add_to_hass(hass)
    old = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{UID}_online", config_entry=entry
    )
    with patch.object(hass.config, "config_dir", str(tmp_path)):
        assert await hass.config_entries.async_setup(entry.entry_id)
    assert public.exists() is bool(folder)
    assert (picture_folder / "x_last.jpg").exists() is not bool(folder)
    assert entry.options == ({"thumbnail_path": folder} if folder else {})
    assert er.async_get(hass).async_get(old.entity_id) is None


async def test_full_local_mode_has_no_cloud_entities(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS, data=PAIRED)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "switch", DOMAIN, f"{UID}_motion_enable", config_entry=entry
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert registry.async_get(old.entity_id) is None
    domains = {
        entity.domain
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert domains == {"binary_sensor", "sensor", "camera", "number", "image", "event", "switch", "button"}
    for key in ("refresh", "test_image"):
        assert entity_id(hass, "button", key) is None
    assert entity_id(hass, "switch", "human_detection") is None


async def test_cloud_settings(hass) -> None:
    entry = make_entry()
    await setup(hass, entry)
    client = entry.runtime_data.client
    client.on_device_properties(UID, {"PIR": 5, "nn_sens": 20, "nn_label": 0})
    await settle(hass)
    registry = er.async_get(hass)
    registry.async_update_entity(
        entity_id(hass, "select", "humanoid_detection"), disabled_by=None
    )
    with patch.object(client, "wakeup_device"):
        await hass.config_entries.async_reload(entry.entry_id)
    client = entry.runtime_data.client
    client.on_device_properties(UID, {"PIR": 5, "nn_sens": 20, "nn_label": 0})
    await settle(hass)
    assert state(hass, "select", "humanoid_detection") == "low"

    async def _select(key: str, option: str) -> None:
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": entity_id(hass, "select", key), "option": option},
            blocking=True,
        )

    with (
        patch.object(client, "wakeup_device") as wake,
        patch.object(client, "update_properties_rest") as write,
    ):
        await _select("humanoid_detection", "high")
        write.assert_called_with(UID, {"nn_sens": 45, "nn_label": 0})
        assert wake.call_count == 1
        write.side_effect = OSError("secret url")
        with pytest.raises(HomeAssistantError, match="cloud refused"):
            await _select("humanoid_detection", "low")
        assert wake.call_count == 1


async def test_diagnostics_hold_nothing_private(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS, data=PAIRED)
    await setup(hass, entry)
    callbacks()["on_hello"](
        fakes.CameraHello(UID, None, "355", MAC, raw={"ssid": "my-wifi"})
    )
    await settle(hass)
    found = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(found, default=str)
    for secret in (UID, MAC, "my-wifi", *ENTRY_DATA.values()):
        assert secret not in text
    assert found["cameras"][0]["firmware"] == "3.5.5"
    assert found["local"]["is_paired"]


async def _wait(hass, seconds: int) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def _checks(hass, count: int, after: int = 0) -> None:
    """Let the manager look for the camera some times."""
    for number in range(after + 1, after + count + 1):
        await _wait(hass, 31 * number)
    await settle(hass)


async def test_silent_camera_is_reported(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    await _checks(hass, 29)
    assert not issue(hass, "no_camera", entry)
    await _checks(hass, 1, after=29)
    assert issue(hass, "no_camera", entry)
    callbacks()["on_hello"](fakes.CameraHello(UID, None))
    assert not issue(hass, "no_camera", entry)


async def test_sleeping_camera_is_not_reported(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS, data=PAIRED)
    await setup(hass, entry)
    fakes.ControlServer.last().is_camera_heard = True
    await _checks(hass, 1)
    assert state(hass, "binary_sensor", "reachable") == "on"
    assert state(hass, "binary_sensor", "online") == "off"
    fakes.ControlServer.last().is_camera_heard = False
    await _checks(hass, 1, after=1)
    assert state(hass, "binary_sensor", "reachable") == "off"
    assert not issue(hass, "no_camera", entry)
    await _checks(hass, 29, after=2)
    assert issue(hass, "no_camera", entry)


async def test_reach_of_the_camera_is_unknown_after_a_start(hass) -> None:
    await setup(hass, make_entry(LOCAL_OPTIONS, data=PAIRED))
    await _checks(hass, 5)
    assert state(hass, "binary_sensor", "reachable") == "unknown"
    await _checks(hass, 1, after=5)
    assert state(hass, "binary_sensor", "reachable") == "off"


async def test_taken_dns_port_is_reported(hass) -> None:
    fakes.FakeServer.start_error[fakes.DnsServer] = PermissionError(errno.EACCES, "denied")
    entry = make_entry(LOCAL_OPTIONS)
    with patch(
        "custom_components.aiwit.local.manager.find_blocked_ports",
        return_value=BlockedPorts([], ["53/udp"]),
    ):
        assert not await setup(hass, entry)
    assert issue(hass, "port_53_forbidden", entry)
    assert not issue(hass, "port_53_busy", entry)
    fakes.FakeServer.start_error.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    assert not issue(hass, "port_53_forbidden", entry)


@pytest.mark.parametrize(("reason", "reported"), [(16, True), (8, False)])
async def test_crash_of_the_camera_is_reported(hass, reason, reported) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    callbacks()["on_hello"](
        fakes.CameraHello(UID, None, raw={"poweron_reason": reason})
    )
    assert bool(issue(hass, "camera_crashed", entry)) is reported


async def test_crash_report_goes_away_after_clean_starts(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    for reason, reported in ((16, True), (8, True), (2, True), (16, True), (8, True), (None, True), (8, True), (2, False)):
        raw = {} if reason is None else {"poweron_reason": reason}
        callbacks()["on_hello"](fakes.CameraHello(UID, None, raw=raw))
        assert bool(issue(hass, "camera_crashed", entry)) is reported


async def test_camera_gets_its_volume_back_after_a_restart(hass) -> None:
    entities = (
        ("number", "ring_volume_setting", 42.0),
        ("sensor", "ssid", "home"),
    )
    registry = er.async_get(hass)
    for platform, key, _ in entities:
        registry.async_get_or_create(platform, DOMAIN, f"{UID}_{key}", suggested_object_id=key)
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(f"{platform}.{key}", str(value)),
                {
                    "native_value": value,
                    "native_unit_of_measurement": None,
                    "native_min_value": 0,
                    "native_max_value": 100,
                    "native_step": 1,
                },
            )
            for platform, key, value in entities
        ],
    )
    await setup(hass, make_entry(LOCAL_OPTIONS, data=PAIRED))
    assert fakes.ControlServer.last().ring_volume == 42
    assert state(hass, "number", "ring_volume_setting") == "42"
    assert state(hass, "sensor", "ssid") == "home"
    assert state(hass, "binary_sensor", "charging") == "unknown"


async def test_newest_picture_is_restored_after_a_change_of_the_mode(
    hass, picture_folder
) -> None:
    store = PictureStore(hass, None)
    await store.async_save_event(UID, "ring", WHEN, b"local")
    await store.async_save_thumbnail(UID, "x/20260103120000.ts2", b"cloud")
    stored = await store.async_load_latest(UID)
    assert (stored.jpeg, stored.kind) == (b"cloud", None)
    await store.async_save_event(UID, "pir", WHEN + timedelta(days=2), b"local again")
    stored = await store.async_load_latest(UID)
    assert (stored.jpeg, stored.kind) == (b"local again", "pir")


async def test_cloud_thumbnail_replaces_the_event_of_the_picture(
    hass, cloud, picture_folder
) -> None:
    await PictureStore(hass, None).async_save_event(UID, "pir", WHEN, b"local")
    cloud["thumbnail"].return_value = (b"cloud", "x/20260103120000.ts2")
    entry = make_entry()
    await setup(hass, entry)
    client = entry.runtime_data.client
    with patch("custom_components.aiwit.coordinator.THUMBNAIL_FETCH_DELAY", 0):
        client.on_ring(UID, {})
        await settle(hass)
        await settle(hass, 2)
    image = hass.states.get(entity_id(hass, "image", "last_event_image"))
    assert image.attributes["event_type"] == "ring"
    assert image.attributes["event_time"] > WHEN
    with patch.object(client, "fetch_latest_thumbnail", return_value=b"manual"):
        await entry.runtime_data.coordinator.async_request_thumbnail(UID)
    await settle(hass, 3)
    image = hass.states.get(entity_id(hass, "image", "last_event_image"))
    assert "event_type" not in image.attributes


@pytest.mark.parametrize("own_folder", [False, True])
async def test_old_thumbnails_go_from_the_default_folder_only(
    hass, tmp_path, picture_folder, own_folder
) -> None:
    folder = tmp_path / "own" if own_folder else picture_folder
    folder.mkdir()
    for number in range(THUMBNAIL_HISTORY_SIZE + 5):
        (folder / f"000000000000_{20260101000000 + number}.jpg").write_bytes(b"old")
    store = PictureStore(hass, str(folder) if own_folder else None)
    await store.async_save_event(UID, "ring", WHEN, b"event")
    await store.async_save_thumbnail(UID, "x/20260201000000.ts2", b"new")
    kept = len(list(folder.glob("000000000000_2026??????????.jpg")))
    assert kept == THUMBNAIL_HISTORY_SIZE + (6 if own_folder else 0)
    assert (folder / "000000000000_20260102T030405Z_ring.jpg").exists()


async def test_diagnostics_of_an_entry_that_cannot_start(hass) -> None:
    entry = make_entry(data={"username": "user@example.com", "password": "secret"})
    assert not await setup(hass, entry)
    found = await async_get_config_entry_diagnostics(hass, entry)
    assert (found["is_running"], found["cameras"], found["local"]) == (False, [], None)
    assert "secret" not in json.dumps(found, default=str)


async def test_human_detection_shows_what_the_camera_reports(hass) -> None:
    entry = make_entry()
    await setup(hass, entry)
    client = entry.runtime_data.client
    client.on_device_properties(UID, {"nn_sens": 20, "nn_label": 0})
    await settle(hass)
    switch = er.async_get(hass).async_get(entity_id(hass, "switch", "human_detection"))
    assert switch.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    coordinator = entry.runtime_data.coordinator
    with (
        patch.object(client, "wakeup_device"),
        patch.object(client, "update_properties_rest") as write,
    ):
        await coordinator.async_set_human_detection(UID, level=45)
        await coordinator.async_set_human_detection(UID, enabled=True)
        write.assert_called_with(UID, {"nn_sens": 45, "nn_label": 1})
        assert coordinator.devices[UID].nn_label is False
        client.on_device_properties(UID, {"nn_sens": 20, "nn_label": 0})
        await hass.async_block_till_done()
        await coordinator.async_set_human_detection(UID, enabled=True)
        write.assert_called_with(UID, {"nn_sens": 20, "nn_label": 1})


async def test_device_shows_the_serial_number_of_the_app(hass) -> None:
    entry = make_entry()
    await setup(hass, entry)
    client = entry.runtime_data.client
    client.on_device_properties(UID, {"mcu_ver": "1.6.8"})
    await settle(hass)
    registry = dr.async_get(hass)

    def _serial() -> str:
        (device,) = dr.async_entries_for_config_entry(registry, entry.entry_id)
        assert device.identifiers == {(DOMAIN, UID)}
        return device.serial_number

    assert _serial() == UID
    client._listed_devices = {UID: {"device_sn": UID, "device_cname": "0000000000000001"}}
    client.on_account_devices([UID])
    await settle(hass, 2)
    assert _serial() == "0000000000000001"

    mcu = er.async_get(hass).async_update_entity(
        entity_id(hass, "sensor", "mcu_version"), disabled_by=None
    )
    await hass.config_entries.async_reload(entry.entry_id)
    entry.runtime_data.client.on_device_properties(UID, {"mcu_ver": "1.6.8"})
    await settle(hass, 3)
    assert hass.states.get(mcu.entity_id).state == "1.6.8"
    assert _serial() == "0000000000000001"

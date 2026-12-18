"""Options flow: mode switch, persistence and media key discovery."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from unittest.mock import patch

from conftest import ENTRY_DATA, HA_IP, LOCAL_OPTIONS, PK, UID, make_entry, setup
import fakes
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import device_registry as dr
import pytest
from test_full_local import OTHER_UID, add_device, callbacks

from custom_components.aiwit.client import AiwitClient
from custom_components.aiwit.clip_archive import find_latest_pk
from custom_components.aiwit.const import DOMAIN

INIT = {
    "username": ENTRY_DATA["username"],
    "password": "",
    "login_sign_key": ENTRY_DATA["login_sign_key"],
    "socket_key": ENTRY_DATA["socket_key"],
    "thumbnail_path": "",
    "mode": "cloud",
}
LOCAL = {
    "advertise_ip": HA_IP,
    "dns_server": True,
    "upstream_dns": "1.1.1.1",
    "camera_host": "api.gdxp.com",
    "rtsp_port": 8654,
    "rtsp_lan": False,
    "max_watch_minutes": 10,
    "confirm": True,
}


async def submit_init(hass, entry, **changes):
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["step_id"] == "init"
    return await hass.config_entries.options.async_configure(
        flow["flow_id"], {**INIT, **changes}
    )


async def submit_local(hass, flow, **changes):
    assert flow["step_id"] == "full_local"
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"], {**LOCAL, **changes}
    )
    await hass.async_block_till_done()
    return result


@pytest.fixture
def reload_spy(hass):
    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as spy:
        yield spy


async def test_thumbnail_path_persists_with_one_reload(hass, reload_spy) -> None:
    entry = make_entry()
    await setup(hass, entry)

    result = await submit_init(hass, entry, thumbnail_path="/media/thumbs")
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {"thumbnail_path": "/media/thumbs"}
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    assert coordinator.thumbnail_path == "/media/thumbs"
    assert reload_spy.call_count == 1

    await submit_init(hass, entry, thumbnail_path="/media/thumbs")
    await hass.async_block_till_done()
    assert entry.options == {"thumbnail_path": "/media/thumbs"}
    assert reload_spy.call_count == 1


async def test_credentials_change_keeps_options_and_local_camera(
    hass, reload_spy
) -> None:
    entry = make_entry(
        {"thumbnail_path": "/media/thumbs"}, data={**ENTRY_DATA, "local_udid": UID}
    )
    await setup(hass, entry)

    await submit_init(
        hass, entry, username="New@example.com", thumbnail_path="/media/thumbs"
    )
    await hass.async_block_till_done()
    assert entry.data == {
        **ENTRY_DATA,
        "username": "New@example.com",
        "local_udid": UID,
    }
    assert entry.unique_id == "new@example.com"
    assert entry.options == {"thumbnail_path": "/media/thumbs"}
    assert reload_spy.call_count == 1


async def test_enable_then_disable_full_local(hass, reload_spy) -> None:
    entry = make_entry({"thumbnail_path": "/media/thumbs"})
    await setup(hass, entry)
    assert not fakes.FakeServer.created

    flow = await submit_init(
        hass, entry, thumbnail_path="/media/thumbs", mode="full_local"
    )
    result = await submit_local(hass, flow, pk=PK)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {**LOCAL_OPTIONS, "thumbnail_path": "/media/thumbs"}
    assert entry.state is ConfigEntryState.LOADED
    assert fakes.FakeServer.running_types() == fakes.ALL_SERVERS
    assert reload_spy.call_count == 1

    result = await submit_init(
        hass, entry, thumbnail_path="/media/thumbs", mode="cloud"
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["mode"] == "cloud"
    assert entry.options["thumbnail_path"] == "/media/thumbs"
    assert entry.state is ConfigEntryState.LOADED
    assert fakes.FakeServer.running_types() == set()
    assert reload_spy.call_count == 2


async def test_local_form_defaults(hass) -> None:
    entry = make_entry()
    await setup(hass, entry)
    flow = await submit_init(hass, entry, mode="full_local")
    suggested = {
        str(key): (key.description or {}).get("suggested_value")
        for key in flow["data_schema"].schema
    }
    assert suggested["advertise_ip"] == HA_IP
    assert suggested["upstream_dns"] == "1.1.1.1"
    assert suggested["camera_host"] == "api.gdxp.com"
    assert suggested["rtsp_port"] == 8654
    assert suggested["rtsp_lan"] is False
    assert suggested["max_watch_minutes"] == 10
    assert suggested["pk"] is None


@pytest.mark.parametrize(
    ("changes", "errors"),
    [
        ({"confirm": False}, {"confirm": "confirm_required"}),
        ({"advertise_ip": "homeassistant"}, {"advertise_ip": "invalid_ip"}),
        ({"advertise_ip": "127.0.0.1"}, {"advertise_ip": "invalid_ip"}),
        ({"upstream_dns": "1.1.1"}, {"upstream_dns": "invalid_ip"}),
        ({"upstream_dns": HA_IP}, {"upstream_dns": "upstream_is_self"}),
        (
            {"advertise_ip": "192.0.2.99", "upstream_dns": "192.0.2.99"},
            {"upstream_dns": "upstream_is_self"},
        ),
        ({"camera_host": "http://api.gdxp.com"}, {"camera_host": "invalid_host"}),
        ({"pk": "short"}, {"pk": "invalid_pk"}),
        ({"pk": "0123456789abcdé!"}, {"pk": "invalid_pk"}),
    ],
)
async def test_local_validation(hass, changes, errors) -> None:
    entry = make_entry()
    await setup(hass, entry)
    flow = await submit_init(hass, entry, mode="full_local")
    result = await submit_local(hass, flow, **{"pk": PK, **changes})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == errors
    assert entry.options == {}

    result = await submit_local(hass, result, pk=PK)
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(("exposed", "host"), [(False, "127.0.0.1"), (True, "0.0.0.0")])
async def test_rtsp_is_exposed_only_on_request(hass, exposed, host) -> None:
    entry = make_entry()
    await setup(hass, entry)
    flow = await submit_init(hass, entry, mode="full_local")
    await submit_local(hass, flow, pk=PK, rtsp_lan=exposed)
    assert entry.options["rtsp_lan"] is exposed
    assert fakes.RtspServer.last().kwargs["host"] == host


@pytest.mark.parametrize("minutes", [-1, 1441])
async def test_watch_limit_is_bounded(hass, minutes) -> None:
    entry = make_entry()
    await setup(hass, entry)
    flow = await submit_init(hass, entry, mode="full_local")
    with pytest.raises(InvalidData):
        await submit_local(hass, flow, pk=PK, max_watch_minutes=minutes)
    await submit_local(hass, flow, pk=PK, max_watch_minutes=0)
    assert entry.options["max_watch_minutes"] == 0


@pytest.mark.parametrize("paired", [False, True])
async def test_forget_the_only_camera_of_the_account(hass, paired) -> None:
    data = {**ENTRY_DATA, "local_udid": UID} if paired else ENTRY_DATA
    entry = make_entry(LOCAL_OPTIONS, data=data)
    entry.add_to_hass(hass)
    add_device(hass, entry)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.data[DOMAIN][entry.entry_id]["client"].known_devices.append(UID)
    assert callbacks()["expected_uid"] == UID

    flow = await submit_init(hass, entry, mode="full_local")
    assert flow["description_placeholders"]["camera"] == UID
    await submit_local(hass, flow, pk=PK, forget_camera=True)
    assert callbacks()["expected_uid"] is None
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)

    callbacks()["on_hello"](fakes.CameraHello(OTHER_UID, None))
    assert entry.data["local_udid"] == OTHER_UID


async def test_pairing_while_the_form_is_open_is_kept(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    flow = await submit_init(hass, entry, password="new", mode="full_local")
    callbacks()["on_hello"](fakes.CameraHello(UID, None))
    await submit_local(hass, flow, pk=PK)
    assert entry.data == {**ENTRY_DATA, "password": "new", "local_udid": UID}


async def test_second_account_is_refused(hass) -> None:
    await setup(hass, make_entry(LOCAL_OPTIONS))
    other = make_entry(unique_id="other@example.com")
    await setup(hass, other)
    flow = await submit_init(hass, other, mode="full_local")
    result = await submit_local(hass, flow, pk=PK)
    assert result["errors"] == {"base": "local_already_used"}


async def test_pk_is_discovered_and_never_logged(hass, cloud, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    entry = make_entry()
    await setup(hass, entry)
    add_device(hass, entry)
    cloud["list_clips"].return_value = {
        "content": {"items": [{"fileName": "a/20260101120000.ts2", "pk": PK}]}
    }
    flow = await submit_init(hass, entry, mode="full_local")
    result = await submit_local(hass, flow)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["pk"] == PK
    assert PK not in caplog.text


@pytest.mark.parametrize("failure", ["no_clip", "no_device", "cloud_down"])
async def test_pk_not_found_asks_for_it(hass, cloud, failure) -> None:
    entry = make_entry()
    await setup(hass, entry)
    if failure != "no_device":
        add_device(hass, entry)
    if failure == "cloud_down":
        cloud["login"].side_effect = OSError("unreachable")
    flow = await submit_init(hass, entry, mode="full_local")
    result = await submit_local(hass, flow)
    assert result["errors"] == {"pk": "pk_not_found"}
    result = await submit_local(hass, result, pk=PK)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_stored_pk_is_kept_when_the_cloud_has_none(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    flow = await submit_init(hass, entry, mode="full_local")
    result = await submit_local(hass, flow, rtsp_port=8655)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["pk"] == PK
    assert entry.options["rtsp_port"] == 8655


def test_find_latest_pk_takes_the_newest_valid_key() -> None:
    days = {
        "20260110": [{"fileName": "x/20260110090000.ts2", "pk": ""}],
        "20260109": [
            {"fileName": "z/20260109080000.ts2", "pk": "older-key-000000"},
            {"fileName": "a/20260109200000.ts2", "pk": PK},
        ],
    }
    asked: list[str] = []

    def list_clips(_self, _udid, day, **_kwargs):
        asked.append(day)
        return {"content": {"items": days.get(day, [])}}

    now = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)
    with patch.object(AiwitClient, "list_clips", list_clips):
        client = AiwitClient("u", "p")
        assert find_latest_pk(client, [UID], now) == PK
        assert asked == ["20260110", "20260109"]
        days.clear()
        asked.clear()
        assert find_latest_pk(client, [UID], now) is None
        assert len(asked) == 8

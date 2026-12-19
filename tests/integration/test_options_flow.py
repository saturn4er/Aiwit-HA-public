"""Options flow: the mode, the settings of each mode, and the paired camera."""

from __future__ import annotations

from unittest.mock import patch

from conftest import ENTRY_DATA, HA_IP, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import device_registry as dr
import pytest
from test_full_local import OTHER_UID, add_device, callbacks

from custom_components.aiwit import async_remove_config_entry_device
from custom_components.aiwit.client import LoginRefused
from custom_components.aiwit.local.manager import BlockedPorts

CLOUD = {"username": ENTRY_DATA["username"], "max_watch_minutes": 10, "advanced": {}}
ADVANCED = {
    "advertise_ip": HA_IP,
    "upstream_dns": "1.1.1.1",
    "rtsp_port": 8654,
    "rtsp_lan": False,
    "motion_picture_interval": 5,
    "proxy_port_80": False,
    "storage_confirmed": False,
}
LOCAL = {
    "dns": "built_in",
    "event_pictures": True,
    "max_watch_minutes": 10,
    "advanced": ADVANCED,
}
CONFIRMED = {**LOCAL, "confirm": True}


async def open_step(hass, entry, step: str):
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert (flow["type"], flow["step_id"]) == (FlowResultType.MENU, "init")
    return await hass.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": step}
    )


async def submit(hass, flow, data: dict):
    result = await hass.config_entries.options.async_configure(flow["flow_id"], data)
    await hass.async_block_till_done()
    return result


def advanced(**changes) -> dict:
    return {"advanced": {**ADVANCED, **changes}}


def fields(flow) -> dict[str, object]:
    """Return the suggested value of every field, those of the sections included."""
    found = {}
    for key, value in flow["data_schema"].schema.items():
        if hasattr(value, "schema"):
            found |= fields({"data_schema": value.schema})
        else:
            found[str(key)] = (key.description or {}).get("suggested_value")
    return found


@pytest.fixture
def reload_spy(hass):
    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as spy:
        yield spy


@pytest.mark.parametrize(
    ("options", "camera", "mode", "menu"),
    [
        ({}, None, "Cloud", ["full_local", "cloud"]),
        (LOCAL_OPTIONS, UID, "Full-local", ["full_local", "cloud", "forget_camera"]),
        (LOCAL_OPTIONS, None, "Full-local", ["full_local", "cloud"]),
    ],
)
async def test_menu_shows_the_mode_and_the_camera(
    hass, options, camera, mode, menu
) -> None:
    entry = make_entry(options, data={**ENTRY_DATA, "local_udid": camera})
    await setup(hass, entry)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["menu_options"] == menu
    assert flow["description_placeholders"] == {"mode": mode, "camera": camera or "–"}


async def test_cloud_settings_persist_with_one_reload(hass, cloud, reload_spy) -> None:
    entry = make_entry()
    await setup(hass, entry)
    for _ in range(2):
        flow = await open_step(hass, entry, "cloud")
        result = await submit(hass, flow, {**CLOUD, "thumbnail_path": "/media/thumbs"})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == {
            "thumbnail_path": "/media/thumbs",
            "max_watch_minutes": 10,
            "mode": "cloud",
        }
        assert entry.data == ENTRY_DATA
        assert reload_spy.call_count == 1
    cloud["login"].assert_not_called()


async def test_new_credentials_are_checked(hass, cloud, reload_spy) -> None:
    entry = make_entry(data={**ENTRY_DATA, "local_udid": UID})
    await setup(hass, entry)
    flow = await open_step(hass, entry, "cloud")
    changed = {**CLOUD, "username": "New@example.com", "password": "other"}
    for error, key in ((LoginRefused(), "invalid_auth"), (OSError(), "cannot_connect")):
        cloud["login"].side_effect = error
        result = await submit(hass, flow, changed)
        assert result["errors"] == {"base": key}
    cloud["login"].side_effect = None
    await submit(hass, flow, changed)
    assert entry.data == {
        **ENTRY_DATA,
        "username": "New@example.com",
        "password": "other",
        "local_udid": UID,
    }
    assert entry.unique_id == "new@example.com"
    assert reload_spy.call_count == 1


async def test_enable_then_disable_full_local(hass, reload_spy) -> None:
    entry = make_entry({"thumbnail_path": "/media/thumbs"})
    await setup(hass, entry)
    flow = await open_step(hass, entry, "full_local")
    flow = await submit(hass, flow, {**CONFIRMED, "thumbnail_path": "/media/thumbs"})
    assert flow["step_id"] == "built_in_dns"
    assert entry.options == {"thumbnail_path": "/media/thumbs"}
    result = await submit(hass, flow, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {**LOCAL_OPTIONS, "thumbnail_path": "/media/thumbs"}
    assert entry.data == ENTRY_DATA
    assert fakes.FakeServer.running_types() == fakes.ALL_SERVERS
    assert reload_spy.call_count == 1

    flow = await open_step(hass, entry, "cloud")
    result = await submit(hass, flow, CLOUD)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["mode"] == "cloud"
    assert "thumbnail_path" not in entry.options
    assert entry.state is ConfigEntryState.LOADED
    assert fakes.FakeServer.running_types() == set()
    assert reload_spy.call_count == 2


async def test_local_form_defaults(hass) -> None:
    entry = make_entry()
    await setup(hass, entry)
    flow = await open_step(hass, entry, "full_local")
    assert fields(flow) == {
        **{k: v for k, v in LOCAL.items() if k != "advanced"},
        **ADVANCED,
        "thumbnail_path": "",
        "confirm": None,
    }
    assert flow["description_placeholders"] == {
        "camera_host": "api.gdxp.com",
        "storage_host": "britain.oss-eu-west-1.aliyuncs.com",
        "ip": HA_IP,
        "ports": "",
    }


@pytest.mark.parametrize(
    ("address", "others"), [(None, []), (HA_IP, ["192.0.2.11"]), ("172.17.0.2", [])]
)
async def test_uncertain_address_is_asked_for(hass, address, others) -> None:
    entry = make_entry()
    await setup(hass, entry)
    base = "homeassistant.components.network"
    with (
        patch(f"{base}.async_get_source_ip", return_value=address),
        patch(f"{base}.async_get_enabled_source_ips", return_value=[address, *others]),
    ):
        flow = await open_step(hass, entry, "full_local")
        assert "advertise_ip" in {str(key) for key in flow["data_schema"].schema}
        suggested = address if others else ""
        assert fields(flow)["advertise_ip"] == suggested
        assert flow["description_placeholders"]["ip"] == (suggested or "?")
        rest = {k: v for k, v in ADVANCED.items() if k != "advertise_ip"}
        flow = await submit(
            hass, flow, {**CONFIRMED, "advertise_ip": "192.0.2.99", "advanced": rest}
        )
        await submit(hass, flow, {})
    assert entry.options["advertise_ip"] == "192.0.2.99"


@pytest.mark.parametrize(
    ("changes", "errors"),
    [
        ({"confirm": False}, {"confirm": "confirm_required"}),
        (advanced(advertise_ip="homeassistant"), {"base": "invalid_advertise_ip"}),
        (advanced(advertise_ip="127.0.0.1"), {"base": "invalid_advertise_ip"}),
        (advanced(upstream_dns="1.1.1"), {"base": "invalid_upstream_dns"}),
        (advanced(upstream_dns=HA_IP), {"base": "upstream_is_self"}),
        (
            advanced(advertise_ip="192.0.2.99", upstream_dns="192.0.2.99"),
            {"base": "upstream_is_self"},
        ),
    ],
)
async def test_local_validation(hass, changes, errors) -> None:
    entry = make_entry()
    await setup(hass, entry)
    flow = await open_step(hass, entry, "full_local")
    result = await submit(hass, flow, {**CONFIRMED, **changes})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == errors
    assert entry.options == {}
    flow = await submit(hass, result, CONFIRMED)
    result = await submit(hass, flow, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_router_records_are_shown(hass) -> None:
    entry = make_entry()
    await setup(hass, entry)
    flow = await open_step(hass, entry, "full_local")
    flow = await submit(hass, flow, {**CONFIRMED, "dns": "router"})
    assert flow["step_id"] == "router_dns"
    assert flow["description_placeholders"]["ip"] == HA_IP
    await submit(hass, flow, {})
    assert entry.options["dns_server"] is False


async def test_only_new_ports_are_checked_in_the_same_mode(hass, blocked_ports) -> None:
    entry = make_entry()
    await setup(hass, entry)
    flow = await open_step(hass, entry, "full_local")
    for found, error, ports in (
        (BlockedPorts(["8888/tcp"], []), "ports_in_use", "8888/tcp"),
        (BlockedPorts([], ["53/udp", "53/tcp"]), "ports_forbidden", "53/udp, 53/tcp"),
    ):
        blocked_ports.return_value = found
        flow = await submit(hass, flow, CONFIRMED)
        assert flow["errors"] == {"base": error}
        assert flow["description_placeholders"]["ports"] == ports
    assert {"53/udp", "8100/tcp", "8654/tcp"} < set(blocked_ports.call_args.args[0])
    blocked_ports.return_value = BlockedPorts([], [])
    await submit(hass, await submit(hass, flow, CONFIRMED), {})

    flow = await open_step(hass, entry, "full_local")
    assert "confirm" not in fields(flow)
    result = await submit(hass, flow, {**LOCAL, **advanced(rtsp_port=8655)})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert blocked_ports.call_args.args[0] == ["8655/tcp"]
    assert entry.options["rtsp_port"] == 8655


@pytest.mark.parametrize(("exposed", "host"), [(False, "127.0.0.1"), (True, "0.0.0.0")])
async def test_rtsp_is_exposed_only_on_request(hass, exposed, host) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    flow = await open_step(hass, entry, "full_local")
    await submit(hass, flow, {**LOCAL, **advanced(rtsp_lan=exposed)})
    assert entry.options["rtsp_lan"] is exposed
    assert fakes.RtspServer.last().kwargs["host"] == host


@pytest.mark.parametrize("minutes", [-1, 1441])
async def test_watch_limit_is_bounded(hass, minutes) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    flow = await open_step(hass, entry, "full_local")
    with pytest.raises(InvalidData):
        await submit(hass, flow, {**LOCAL, "max_watch_minutes": minutes})
    await submit(hass, flow, {**LOCAL, "max_watch_minutes": 0})
    assert entry.options["max_watch_minutes"] == 0


@pytest.mark.parametrize("paired", [False, True])
async def test_forget_the_only_camera_of_the_account(hass, paired) -> None:
    data = {**ENTRY_DATA, "local_udid": UID} if paired else ENTRY_DATA
    entry = make_entry(LOCAL_OPTIONS, data=data)
    entry.add_to_hass(hass)
    add_device(hass, entry)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entry.runtime_data.client.known_devices.append(UID)
    assert callbacks()["expected_uid"] == UID

    flow = await open_step(hass, entry, "forget_camera")
    assert flow["description_placeholders"]["camera"] == UID
    assert entry.data == data
    await submit(hass, flow, {})
    assert entry.options == LOCAL_OPTIONS
    assert callbacks()["expected_uid"] is None
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)

    callbacks()["on_hello"](fakes.CameraHello(OTHER_UID, None))
    assert entry.data["local_udid"] == OTHER_UID


async def test_device_of_the_paired_camera_can_be_deleted(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS, data={"local_udid": UID})
    await setup(hass, entry)
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert await async_remove_config_entry_device(hass, entry, device)
    await hass.async_block_till_done()
    assert entry.data == {"local_udid": None}
    assert callbacks()["expected_uid"] is None


async def test_device_of_the_account_cannot_be_deleted(hass) -> None:
    entry = make_entry()
    await setup(hass, entry)
    add_device(hass, entry)
    entry.runtime_data.client.known_devices.append(UID)
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert not await async_remove_config_entry_device(hass, entry, device)


async def test_pairing_while_the_form_is_open_is_kept(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS)
    await setup(hass, entry)
    flow = await open_step(hass, entry, "full_local")
    callbacks()["on_hello"](fakes.CameraHello(UID, None))
    await submit(hass, flow, {**LOCAL, **advanced(rtsp_port=8655)})
    assert entry.data == {**ENTRY_DATA, "local_udid": UID}


async def test_second_account_is_refused(hass) -> None:
    await setup(hass, make_entry(LOCAL_OPTIONS))
    other = make_entry(unique_id="other@example.com")
    await setup(hass, other)
    flow = await open_step(hass, other, "full_local")
    result = await submit(hass, flow, CONFIRMED)
    assert result["errors"] == {"base": "local_already_used"}


async def test_entry_without_keys_asks_for_the_password_and_the_keys(hass, cloud) -> None:
    data = {k: v for k, v in ENTRY_DATA.items() if k not in ("login_sign_key", "socket_key")}
    entry = make_entry(data=data)
    assert not await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["step_id"] == "reauth_confirm"

    async def _submit(**advanced):
        return await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"password": "new", "advanced": advanced}
        )

    assert (await _submit())["errors"] == {"base": "keys_required"}
    keys = {"login_sign_key": "sign-key", "socket_key": "socket-key"}
    cloud["login"].side_effect = LoginRefused
    assert (await _submit(**keys))["errors"] == {"base": "invalid_auth"}
    cloud["login"].side_effect = None
    assert (await _submit(**keys))["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data == {**ENTRY_DATA, "password": "new"}
    assert entry.state is ConfigEntryState.LOADED


async def test_refused_login_asks_for_the_password(hass) -> None:
    entry = make_entry()
    await setup(hass, entry)
    entry.runtime_data.client.on_login_refused()
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == "reauth"


@pytest.mark.parametrize("step", ["cloud", "full_local"])
async def test_picture_folder_is_checked(hass, tmp_path, step) -> None:
    entry = make_entry()
    await setup(hass, entry)
    file = tmp_path / "file"
    file.write_text("x")
    valid = CLOUD if step == "cloud" else CONFIRMED
    flow = await open_step(hass, entry, step)
    for folder, error in (
        ("aiwit/pictures", "folder_not_absolute"),
        (str(file / "pictures"), "folder_not_writable"),
    ):
        flow = await submit(hass, flow, {**valid, "thumbnail_path": folder})
        assert flow["errors"] == {"thumbnail_path": error}
    with patch("custom_components.aiwit.config_flow.os.access", return_value=False):
        flow = await submit(hass, flow, {**valid, "thumbnail_path": str(tmp_path)})
    assert flow["errors"] == {"thumbnail_path": "folder_not_writable"}
    folder = tmp_path / "new" / "pictures"
    result = await submit(hass, flow, {**valid, "thumbnail_path": str(folder)})
    assert "errors" not in result or not result["errors"]
    assert not folder.parent.exists()

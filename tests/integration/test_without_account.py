"""Setup and options of an entry without an Aiwit account."""

from __future__ import annotations

from unittest.mock import PropertyMock, patch

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from test_full_local import OTHER_UID, callbacks, settle, state
from test_options_flow import CLOUD, CONFIRMED, LOCAL, open_step, submit

from custom_components.aiwit.client import AiwitClient
from custom_components.aiwit.const import DOMAIN

ACCOUNT = {k: v for k, v in ENTRY_DATA.items() if k != "udid"}


@pytest.fixture
def vendor():
    """Record every way to reach the vendor cloud."""
    with (
        patch("custom_components.aiwit.AiwitClient") as setup_client,
        patch("custom_components.aiwit.config_flow.AiwitClient") as flow_client,
        patch("requests.sessions.Session.request") as request,
        patch("socket.create_connection") as connect,
        patch("socket.getaddrinfo") as resolve,
    ):
        yield (setup_client, flow_client, request, connect, resolve)


async def start_flow(hass, choice):
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert flow["type"] is FlowResultType.MENU
    assert flow["menu_options"] == ["full_local", "cloud"]
    return await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"next_step_id": choice}
    )


@pytest.fixture
async def entry(hass):
    entry = make_entry(LOCAL_OPTIONS, data={"local_udid": UID}, unique_id="full_local")
    await setup(hass, entry)
    return entry


async def test_no_vendor_traffic(hass, vendor) -> None:
    flow = await start_flow(hass, "full_local")
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], CONFIRMED)
    assert flow["step_id"] == "built_in_dns"
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert (entry.unique_id, entry.data, entry.options) == (
        "full_local",
        {},
        LOCAL_OPTIONS,
    )
    assert entry.state is ConfigEntryState.LOADED

    callbacks()["on_hello"](fakes.CameraHello(UID, "RING"))
    callbacks()["on_properties"](UID, {"rssi": -60, "battery_level": 80})
    for _ in range(3):
        await settle(hass, 60)
    assert state(hass, "sensor", "battery") == "80"
    assert state(hass, "sensor", "rssi") == "-60"
    assert state(hass, "binary_sensor", "online") == "on"
    assert {
        e.domain for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    } == {"binary_sensor", "sensor", "camera", "number", "switch", "image", "event", "button"}

    with pytest.raises(HomeAssistantError, match="without an Aiwit account"):
        await hass.services.async_call(
            DOMAIN,
            "archive_event_clip",
            {
                "device_udid": UID,
                "event_type": "ring",
                "event_timestamp": "2026-01-01T00:00:00Z",
                "output_root": "/tmp",
            },
            blocking=True,
        )

    await submit(hass, await open_step(hass, entry, "full_local"), LOCAL)
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert await hass.config_entries.async_unload(entry.entry_id)
    for spy in vendor:
        spy.assert_not_called()
    assert hass.config_entries.flow.async_progress() == []


async def test_second_local_entry_is_refused(hass, entry) -> None:
    result = await start_flow(hass, "full_local")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_local_account_entry_excludes_a_local_entry(hass) -> None:
    await setup(hass, make_entry(LOCAL_OPTIONS))
    result = await start_flow(hass, "full_local")
    assert result["reason"] == "local_already_used"


async def test_account_flow(hass, cloud) -> None:
    flow = await start_flow(hass, "cloud")
    assert flow["step_id"] == "cloud"
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], ACCOUNT)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == ENTRY_DATA["username"]
    cloud["start"].assert_called_once()


@pytest.fixture
def listed():
    """The cameras of the account."""
    with patch.object(
        AiwitClient, "listed_devices", new_callable=PropertyMock, return_value=[UID]
    ) as cameras:
        yield cameras


async def add_account(hass):
    flow = await start_flow(hass, "cloud")
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], ACCOUNT)
    await hass.async_block_till_done()
    return result


async def test_account_without_a_free_camera_is_refused(hass, cloud, entry, listed) -> None:
    result = await add_account(hass)
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "cameras_taken")
    assert result["description_placeholders"] == {"owners": entry.title}
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    cloud["start"].assert_not_called()


@pytest.mark.parametrize("cameras", [[], [UID, OTHER_UID]])
async def test_account_with_a_free_or_unknown_camera_is_added(
    hass, entry, listed, cameras
) -> None:
    listed.return_value = cameras
    assert (await add_account(hass))["type"] is FlowResultType.CREATE_ENTRY


async def test_account_that_has_an_entry_is_not_logged_in(hass, cloud) -> None:
    await setup(hass, make_entry())
    assert (await add_account(hass))["reason"] == "already_configured"
    cloud["login"].assert_not_called()


async def test_local_settings_are_stored(hass, entry) -> None:
    flow = await open_step(hass, entry, "full_local")
    await submit(hass, flow, {**LOCAL, "dns": "router"})
    assert entry.options == {**LOCAL_OPTIONS, "dns_server": False}
    assert entry.data == {"local_udid": UID}


async def test_forget_the_paired_camera(hass, entry) -> None:
    await submit(hass, await open_step(hass, entry, "forget_camera"), {})
    assert entry.data == {"local_udid": None}
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) == []
    assert callbacks()["expected_uid"] is None
    callbacks()["on_hello"](fakes.CameraHello(OTHER_UID, None))
    assert entry.data == {"local_udid": OTHER_UID}


NEW_ACCOUNT = {
    **CLOUD,
    "password": ENTRY_DATA["password"],
    "advanced": {"login_sign_key": "sign-key", "socket_key": "socket-key"},
}


async def test_switch_to_the_cloud_and_back(hass, cloud, entry) -> None:
    flow = await open_step(hass, entry, "cloud")
    for data, errors in (
        ({**NEW_ACCOUNT, "password": ""}, {"password": "password_required"}),
        ({**NEW_ACCOUNT, "advanced": {}}, {"base": "keys_required"}),
    ):
        assert (await submit(hass, flow, data))["errors"] == errors
    cloud["login"].side_effect = OSError("unreachable")
    assert (await submit(hass, flow, NEW_ACCOUNT))["errors"] == {"base": "cannot_connect"}
    assert entry.options["mode"] == "full_local"

    cloud["login"].side_effect = None
    await submit(hass, flow, NEW_ACCOUNT)
    assert entry.state is ConfigEntryState.LOADED
    assert (entry.options["mode"], entry.unique_id) == ("cloud", ENTRY_DATA["username"])
    assert fakes.FakeServer.running_types() == set()
    cloud["start"].assert_called_once()

    account = dict(entry.data)
    flow = await submit(hass, await open_step(hass, entry, "full_local"), CONFIRMED)
    await submit(hass, flow, {})
    assert entry.options["mode"] == "full_local"
    assert entry.data == account
    assert fakes.FakeServer.running_types() == fakes.ALL_SERVERS


async def test_account_of_another_entry_is_refused(hass, entry) -> None:
    await setup(hass, make_entry())
    result = await submit(hass, await open_step(hass, entry, "cloud"), NEW_ACCOUNT)
    assert result["errors"] == {"base": "already_configured"}

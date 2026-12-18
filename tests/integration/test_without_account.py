"""Setup and options of an entry without an Aiwit account."""

from __future__ import annotations

from unittest.mock import patch

from conftest import ENTRY_DATA, LOCAL_OPTIONS, PK, UID, make_entry, setup
import fakes
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from test_full_local import OTHER_UID, callbacks, settle, state
from test_options_flow import LOCAL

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
    assert flow["menu_options"] == ["account", "full_local"]
    return await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"next_step_id": choice}
    )


async def start_options(hass, entry, choice):
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["menu_options"] == ["full_local", "account"]
    return await hass.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": choice}
    )


@pytest.fixture
async def entry(hass):
    entry = make_entry(LOCAL_OPTIONS, data={"local_udid": UID}, unique_id="full_local")
    await setup(hass, entry)
    return entry


async def test_no_vendor_traffic(hass, vendor) -> None:
    flow = await start_flow(hass, "full_local")
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {**LOCAL, "pk": PK}
    )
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
    assert state(hass, "sensor", "online") == "online"
    assert {
        e.domain for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    } == {"binary_sensor", "sensor", "camera", "number"}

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

    flow = await start_options(hass, entry, "full_local")
    await hass.config_entries.options.async_configure(flow["flow_id"], LOCAL)
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert await hass.config_entries.async_unload(entry.entry_id)
    for spy in vendor:
        spy.assert_not_called()
    assert hass.config_entries.flow.async_progress() == []


@pytest.mark.parametrize("pk", ["", "short"])
async def test_media_key_is_required(hass, pk) -> None:
    flow = await start_flow(hass, "full_local")
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {**LOCAL, "pk": pk}
    )
    assert list(result["errors"]) == ["pk"]


async def test_second_local_entry_is_refused(hass, entry) -> None:
    result = await start_flow(hass, "full_local")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_local_account_entry_excludes_a_local_entry(hass) -> None:
    await setup(hass, make_entry(LOCAL_OPTIONS))
    result = await start_flow(hass, "full_local")
    assert result["reason"] == "local_already_used"


async def test_account_flow(hass, cloud) -> None:
    flow = await start_flow(hass, "account")
    assert flow["step_id"] == "account"
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], ACCOUNT)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == ENTRY_DATA["username"]
    cloud["start"].assert_called_once()


async def test_empty_media_key_keeps_the_stored_one(hass, entry) -> None:
    flow = await start_options(hass, entry, "full_local")
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {**LOCAL, "dns_server": False}
    )
    await hass.async_block_till_done()
    assert entry.options == {**LOCAL_OPTIONS, "dns_server": False}
    assert entry.data == {"local_udid": UID}


async def test_forget_the_paired_camera(hass, entry) -> None:
    flow = await start_options(hass, entry, "full_local")
    assert flow["description_placeholders"]["camera"] == UID
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {**LOCAL, "forget_camera": True}
    )
    await hass.async_block_till_done()
    assert entry.data == {"local_udid": None}
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) == []
    assert callbacks()["expected_uid"] is None
    callbacks()["on_hello"](fakes.CameraHello(OTHER_UID, None))
    assert entry.data == {"local_udid": OTHER_UID}


async def test_switch_to_the_cloud_and_back(hass, cloud, entry) -> None:
    flow = await start_options(hass, entry, "account")
    cloud["login"].side_effect = OSError("unreachable")
    result = await hass.config_entries.options.async_configure(flow["flow_id"], ACCOUNT)
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.options["mode"] == "full_local"

    cloud["login"].side_effect = None
    await hass.config_entries.options.async_configure(flow["flow_id"], ACCOUNT)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert (entry.options["mode"], entry.unique_id) == ("cloud", ENTRY_DATA["username"])
    assert fakes.FakeServer.running_types() == set()
    cloud["start"].assert_called_once()

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {**ACCOUNT, "mode": "full_local"}
    )
    await hass.config_entries.options.async_configure(flow["flow_id"], LOCAL)
    await hass.async_block_till_done()
    assert entry.options["mode"] == "full_local"
    assert fakes.FakeServer.running_types() == fakes.ALL_SERVERS


async def test_account_of_another_entry_is_refused(hass, entry) -> None:
    await setup(hass, make_entry())
    flow = await start_options(hass, entry, "account")
    result = await hass.config_entries.options.async_configure(flow["flow_id"], ACCOUNT)
    assert result["errors"] == {"base": "already_configured"}

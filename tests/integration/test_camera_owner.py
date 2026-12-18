"""A camera is served by one config entry only."""

from __future__ import annotations

from unittest.mock import patch

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events
from test_full_local import OTHER_UID, add_device, callbacks, settle, state
from test_options_flow import LOCAL

from custom_components.aiwit.const import DOMAIN
from custom_components.aiwit.pairing import async_remove_camera


def issues(hass) -> list[tuple[str, str]]:
    """Return the camera and the owner that each repair issue names."""
    return [
        (issue.translation_placeholders["camera"], issue.translation_placeholders["owner"])
        for (domain, _), issue in ir.async_get(hass).issues.items()
        if domain == DOMAIN
    ]


def cameras(hass, entry) -> set[str]:
    """Return the cameras that the entry has entities for."""
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    return {entity.unique_id[: len(UID)] for entity in entities}


async def connect(hass, entry, *uids: str):
    """Let the vendor cloud report the cameras of the account."""
    client = hass.data[DOMAIN][entry.entry_id]["client"]
    client.known_devices.extend(uids)
    client.on_connected()
    await settle(hass)
    return client


@pytest.fixture(autouse=True)
def _no_thumbnail_delay():
    base = "custom_components.aiwit.coordinator"
    with (
        patch(f"{base}.THUMBNAIL_FETCH_DELAY", 0),
        patch(f"{base}.THUMBNAIL_RETRY_DELAY", 0),
    ):
        yield


@pytest.fixture
def account():
    return make_entry()


@pytest.fixture
def local():
    return make_entry(LOCAL_OPTIONS, data={}, unique_id="full_local", title="Local")


async def test_camera_of_an_account_is_not_paired(hass, account, local) -> None:
    await setup(hass, account)
    client = await connect(hass, account, UID)
    await setup(hass, local)
    assert callbacks()["can_pair"](UID) is False
    callbacks()["on_hello"](fakes.CameraHello(UID, "RING"))
    await settle(hass)
    assert local.data == {}
    assert cameras(hass, local) == set()
    assert issues(hass) == [(UID, account.title)]

    client.on_ring(UID, {})
    client.on_device_info(UID, {"battery_percent": 42})
    await settle(hass)
    assert state(hass, "binary_sensor", "ring") == "on"
    assert state(hass, "sensor", "battery") == "42"

    assert callbacks()["can_pair"](OTHER_UID) is True
    callbacks()["on_hello"](fakes.CameraHello(OTHER_UID, "RING"))
    await settle(hass)
    assert local.data == {"local_udid": OTHER_UID}
    assert state(hass, "binary_sensor", "ring", OTHER_UID) == "on"


async def test_camera_is_refused_before_it_is_registered_as_a_device(
    hass, account, local
) -> None:
    await setup(hass, local)
    await setup(hass, account)
    hass.data[DOMAIN][account.entry_id]["client"].on_state(UID, {"state": 1})
    await hass.async_block_till_done()
    assert cameras(hass, account) == set()
    assert callbacks()["can_pair"](UID) is False


async def test_account_skips_the_camera_of_a_local_entry(hass, account, local) -> None:
    events = async_capture_events(hass, "aiwit_event")
    await setup(hass, local)
    callbacks()["on_hello"](fakes.CameraHello(UID, None))
    await setup(hass, account)
    client = await connect(hass, account, UID, OTHER_UID)
    client.on_ring(UID, {})
    client.on_device_info(UID, {"battery_percent": 10})
    client.on_ring(OTHER_UID, {})
    await settle(hass)
    assert cameras(hass, account) == {OTHER_UID}
    assert cameras(hass, local) == {UID}
    assert issues(hass) == [(UID, local.title)]
    assert [e.data["device_udid"] for e in events] == [OTHER_UID]
    assert state(hass, "binary_sensor", "ring", OTHER_UID) == "on"

    await hass.config_entries.async_remove(local.entry_id)
    client.on_ring(UID, {})
    await settle(hass)
    assert cameras(hass, account) == {UID, OTHER_UID}
    assert issues(hass) == []


async def test_two_accounts_with_the_same_camera(hass, account) -> None:
    await setup(hass, account)
    await connect(hass, account, UID)
    other = make_entry(data={**ENTRY_DATA, "username": "other@example.com"})
    await setup(hass, other)
    await connect(hass, other, UID, OTHER_UID)
    assert cameras(hass, account) == {UID}
    assert cameras(hass, other) == {OTHER_UID}

    await hass.config_entries.async_remove(other.entry_id)
    assert issues(hass) == []


@pytest.mark.parametrize("local_first", [False, True])
async def test_owner_does_not_depend_on_the_load_order(
    hass, account, local, local_first
) -> None:
    account.add_to_hass(hass)
    add_device(hass, account)
    local.add_to_hass(hass)
    add_device(hass, local)
    hass.config_entries.async_update_entry(local, data={"local_udid": UID})
    entries = [local, account] if local_first else [account, local]
    for entry in entries:
        if entry.state is ConfigEntryState.NOT_LOADED:
            await hass.config_entries.async_setup(entry.entry_id)
    await connect(hass, account, UID)
    assert account.state is ConfigEntryState.LOADED
    assert local.state is ConfigEntryState.SETUP_RETRY
    assert fakes.FakeServer.running_types() == {fakes.RtspServer}
    assert cameras(hass, account) == {UID}
    assert issues(hass) == [(UID, account.title)]

    flow = await hass.config_entries.options.async_init(local.entry_id)
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": "full_local"}
    )
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {**LOCAL, "forget_camera": True}
    )
    await hass.async_block_till_done()
    assert local.state is ConfigEntryState.LOADED
    assert issues(hass) == []
    assert cameras(hass, account) == {UID}
    assert state(hass, "sensor", "online") == "online"


async def test_remove_camera_leaves_the_other_entry_alone(
    hass, account, local, caplog
) -> None:
    for entry in (account, local):
        entry.add_to_hass(hass)
        add_device(hass, entry)
    registry = dr.async_get(hass)
    async_remove_camera(hass, local, UID)
    assert dr.async_entries_for_config_entry(registry, local.entry_id) == []
    assert len(dr.async_entries_for_config_entry(registry, account.entry_id)) == 1
    assert "Detected that" not in caplog.text


def missing(hass) -> set[str]:
    return {
        issue.translation_placeholders["camera"]
        for (domain, _), issue in ir.async_get(hass).issues.items()
        if domain == DOMAIN and issue.translation_key == "camera_not_in_account"
    }


async def test_account_without_the_camera_is_reported(hass, account) -> None:
    account.add_to_hass(hass)
    add_device(hass, account)
    await hass.config_entries.async_setup(account.entry_id)
    client = hass.data[DOMAIN][account.entry_id]["client"]

    client._listed_devices = {}
    client._handle_message({"cmd": "login", "err_no": 0, "devices": []})
    await settle(hass)
    assert missing(hass) == {UID}
    assert dr.async_entries_for_config_entry(dr.async_get(hass), account.entry_id)

    client.on_state(UID, {"state": 2})
    await settle(hass)
    assert missing(hass) == set()
    assert state(hass, "sensor", "online") == "online"

    client._listed_devices = {}
    client._handle_message({"cmd": "login", "err_no": 0, "devices": []})
    await settle(hass)
    assert missing(hass) == {UID}
    await hass.config_entries.async_unload(account.entry_id)
    assert missing(hass) == set()


async def test_locally_served_camera_may_be_missing_from_the_account(hass) -> None:
    entry = make_entry(LOCAL_OPTIONS, data={**ENTRY_DATA, "local_udid": UID})
    entry.add_to_hass(hass)
    add_device(hass, entry)
    await hass.config_entries.async_setup(entry.entry_id)
    client = hass.data[DOMAIN][entry.entry_id]["client"]
    client._listed_devices = {}
    client._handle_message({"cmd": "login", "err_no": 0, "devices": []})
    await settle(hass)
    assert missing(hass) == set()

"""Ring volume: the entity shows what the camera confirmed."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import async_get_persistent_notifications
from test_full_local import settle, state

from custom_components.aiwit.client import AiwitClient
from custom_components.aiwit.const import DOMAIN

KEY = "ring_volume_setting"


@pytest.fixture(autouse=True)
def rest():
    with patch.object(AiwitClient, "update_properties_rest", return_value={}) as rest:
        yield rest


@pytest.fixture
def short_timeout():
    with patch("custom_components.aiwit.coordinator.RING_VOLUME_TIMEOUT", 0.05):
        yield


def change(hass, value: int) -> asyncio.Task:
    entity_id = er.async_get(hass).async_get_entity_id("number", DOMAIN, f"{UID}_{KEY}")
    return asyncio.create_task(
        hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
        )
    )


def attributes(hass) -> dict:
    entity_id = er.async_get(hass).async_get_entity_id("number", DOMAIN, f"{UID}_{KEY}")
    return hass.states.get(entity_id).attributes


async def until(condition) -> None:
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.fixture
async def cloud_client(hass) -> AiwitClient:
    entry = make_entry()
    await setup(hass, entry)
    client = entry.runtime_data.client
    client._sock = object()
    client.sent = []
    client._send = client.sent.append
    client._handle_message(
        {"cmd": "device-properties", "udid": UID, "properties": {"ring_volume": 56}}
    )
    await settle(hass)
    assert state(hass, "number", KEY) == "56"
    return client


def echo(value: int) -> dict:
    return {
        "cmd": "set-property",
        "err_no": 0,
        "msg_type": "notification",
        "udid": UID,
        "properties": [{"category": "ring_volume", "value": value}],
    }


async def test_slider_has_the_range_of_the_app(hass, cloud_client) -> None:
    shown = attributes(hass)
    assert (shown["min"], shown["max"], shown["step"], shown["mode"]) == (0, 100, 1, "slider")
    assert state(hass, "number", "ring_volume_setting") == "56"
    assert shown["reported_volume"] == 56
    assert "pending" not in shown


async def test_cloud_change_waits_for_the_echo(hass, cloud_client, rest) -> None:
    call = change(hass, 40)
    await until(lambda: cloud_client.sent)
    assert cloud_client.sent == [
        {
            "cmd": "set-property",
            "udid": "app-udid",
            "peer": UID,
            "properties": [{"category": "ring_volume", "value": 40}],
        }
    ]
    cloud_client._handle_message({"cmd": "set-property", "err_no": 0})
    await asyncio.sleep(0.05)
    assert not call.done()
    assert state(hass, "number", KEY) == "56"
    rest.assert_not_called()

    cloud_client._handle_message(echo(40))
    await call
    await settle(hass)
    assert state(hass, "number", KEY) == "40"
    assert state(hass, "number", "ring_volume_setting") == "40"
    rest.assert_called_once_with(UID, {"ring_volume": 40})


async def test_cloud_change_without_echo_fails(hass, cloud_client, rest, short_timeout) -> None:
    call = change(hass, 40)
    with pytest.raises(HomeAssistantError) as error:
        await call
    assert error.value.translation_key == "ring_volume_unconfirmed"
    assert state(hass, "number", KEY) == "56"
    rest.assert_not_called()


async def test_cloud_refusal_fails(hass, cloud_client, rest) -> None:
    call = change(hass, 40)
    await until(lambda: cloud_client.sent)
    cloud_client._handle_message({"cmd": "set-property", "err_no": -3})
    with pytest.raises(HomeAssistantError) as error:
        await call
    assert error.value.translation_key == "ring_volume_refused"
    assert state(hass, "number", KEY) == "56"
    rest.assert_not_called()


async def test_disconnected_cloud_fails(hass, cloud_client) -> None:
    cloud_client._sock = None
    with pytest.raises(HomeAssistantError) as error:
        await change(hass, 40)
    assert error.value.translation_key == "ring_volume_offline"


async def test_dragging_reports_only_the_last_change(hass, cloud_client, rest) -> None:
    older = []
    for value in (50, 45, 40):
        older.append(change(hass, value))
        await until(lambda: len(cloud_client.sent) == len(older))
    last = change(hass, 30)
    await asyncio.gather(*older)
    await until(lambda: len(cloud_client.sent) == 4)
    rest.assert_not_called()

    cloud_client._handle_message(echo(40))
    cloud_client._handle_message({**echo(45), "err_no": -3})
    await asyncio.sleep(0.05)
    assert not last.done()
    cloud_client._handle_message(echo(30))
    await last
    await settle(hass)
    assert state(hass, "number", KEY) == "30"
    rest.assert_called_once_with(UID, {"ring_volume": 30})


async def test_dragging_still_reports_a_failure_of_the_last_change(hass, cloud_client) -> None:
    older = change(hass, 40)
    await until(lambda: cloud_client.sent)
    last = change(hass, 30)
    await older
    await until(lambda: len(cloud_client.sent) == 2)
    cloud_client._handle_message({"cmd": "set-property", "err_no": -3})
    with pytest.raises(HomeAssistantError) as error:
        await last
    assert error.value.translation_key == "ring_volume_refused"


@pytest.fixture
async def control(hass) -> fakes.ControlServer:
    entry = make_entry(LOCAL_OPTIONS, data={**ENTRY_DATA, "local_udid": UID})
    await setup(hass, entry)
    control = fakes.ControlServer.last()
    control.kwargs["on_properties"](UID, {"ring_volume": 56})
    await settle(hass)
    assert control.ring_volume == 56
    return control


async def test_local_change_of_an_awake_camera(hass, control) -> None:
    control.connected = True
    call = change(hass, 40)
    await until(lambda: control.volumes)
    assert state(hass, "number", KEY) == "56"
    control.kwargs["on_property_set"](UID, {"ring_volume": 40}, True)
    await call
    await settle(hass)
    assert state(hass, "number", KEY) == "40"
    assert control.ring_volume == 40
    assert control.wakes == 0


async def test_local_dragging_ends_the_older_change_quietly(hass, control) -> None:
    control.connected = True
    older = change(hass, 40)
    await until(lambda: control.volumes == [40])
    last = change(hass, 30)
    await older
    await until(lambda: control.volumes == [40, 30])
    control.kwargs["on_property_set"](UID, {"ring_volume": 30}, True)
    await last


async def test_local_change_waits_for_the_next_registration(hass, control) -> None:
    await change(hass, 30)
    await change(hass, 40)
    assert control.volumes == []
    assert control.wakes == 0
    assert state(hass, "number", KEY) == "40"
    assert (attributes(hass)["pending"], attributes(hass)["pending_volume"]) == (True, 40)
    assert attributes(hass)["reported_volume"] == 56
    entity = hass.data["entity_components"]["number"].get_entity(
        er.async_get(hass).async_get_entity_id("number", DOMAIN, f"{UID}_{KEY}")
    )
    assert entity.extra_restore_state_data.native_value == 56

    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, "PIR"))
    await until(lambda: control.volumes == [40])
    control.kwargs["on_property_set"](UID, {"ring_volume": 40}, True)
    await settle(hass)
    assert state(hass, "number", KEY) == "40"
    assert (attributes(hass)["pending"], attributes(hass)["pending_volume"]) == (False, None)
    assert attributes(hass)["reported_volume"] == 40
    assert async_get_persistent_notifications(hass) == {}


async def test_failed_pending_change_is_reported(hass, control, short_timeout) -> None:
    await change(hass, 40)
    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, "PIR"))
    await until(lambda: control.volumes == [40])
    await until(lambda: async_get_persistent_notifications(hass))
    (notification,) = async_get_persistent_notifications(hass).values()
    assert notification["message"] == (
        "The camera did not confirm the new ring volume. Requested value: 40."
    )
    assert state(hass, "number", KEY) == "56"

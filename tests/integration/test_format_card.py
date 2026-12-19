"""Formatting the SD card: only on request, and confirmed by the camera."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from test_full_local import settle
from test_ring_volume import until

from custom_components.aiwit.const import DOMAIN

INFO = {"tf_volume": 7385, "tf_free_space": 7385}
DONE = {"what": 131097, "info": INFO, "uid": UID, "err_no": 0, "ret": 0}


async def load(hass, entry) -> None:
    """Set up an entry whose format button has been enabled by the user."""
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "button", DOMAIN, f"{UID}_format_sd_card", config_entry=entry, disabled_by=None
    )
    await setup(hass, entry)
    await settle(hass)


@pytest.fixture
def local_entry():
    return make_entry(LOCAL_OPTIONS, data={**ENTRY_DATA, "local_udid": UID})


@pytest.fixture
async def control(hass, local_entry) -> fakes.ControlServer:
    await load(hass, local_entry)
    return fakes.ControlServer.last()


@pytest.fixture
async def client(hass):
    entry = make_entry()
    entry.add_to_hass(hass)
    await load(hass, entry)
    client = entry.runtime_data.client
    client._sock = object()
    client.sent = []
    client._send = client.sent.append
    client.on_device_properties(UID, {"ring_volume": 50})
    await settle(hass)
    return client


def press(hass) -> asyncio.Task:
    entity_id = er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{UID}_format_sd_card"
    )
    return asyncio.create_task(
        hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    )


async def fails(call: asyncio.Task, error: str) -> None:
    with pytest.raises(HomeAssistantError) as raised:
        await call
    assert raised.value.translation_key == f"sd_format_{error}"


def storage(entry) -> tuple:
    device = entry.runtime_data.coordinator.devices[UID]
    return device.sd_size, device.sd_free


@pytest.mark.parametrize("options", [None, LOCAL_OPTIONS])
async def test_button_is_disabled_by_default(hass, options) -> None:
    entry = make_entry(options, data={**ENTRY_DATA, "local_udid": UID})
    await setup(hass, entry)
    entry.runtime_data.coordinator._ensure_device(UID)
    await settle(hass)
    registry = er.async_get(hass)
    button = registry.async_get(
        registry.async_get_entity_id("button", DOMAIN, f"{UID}_format_sd_card")
    )
    assert button.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert button.entity_category is EntityCategory.CONFIG


async def test_awake_camera_formats_its_card(hass, control, local_entry, caplog) -> None:
    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, "WIFI"))
    await settle(hass)
    assert control.formats == 0
    call = press(hass)
    await until(lambda: control.formats)
    assert (control.formats, control.wakes) == (1, 0)
    await fails(press(hass), "running")
    assert "erase its SD card" in caplog.text
    assert UID not in caplog.text.split("Sent the camera")[1].split("\n")[0]

    control.kwargs["on_card_formatted"](UID, DONE)
    await call
    assert storage(local_entry) == (7385, 7385)
    assert control.formats == 1


async def test_sleeping_camera_is_woken_and_kept_awake(hass, control) -> None:
    call = press(hass)
    await until(lambda: control.wakes)
    assert (control.formats, control.wakes) == (0, 1)
    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, "WIFI"))
    await until(lambda: control.formats)
    for second in range(1, 41):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=second))
        await asyncio.sleep(0)
    assert control.ended == 0
    control.kwargs["on_card_formatted"](UID, DONE)
    await call
    for second in range(41, 48):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=second))
        await hass.async_block_till_done()
    assert control.ended


async def test_request_for_an_absent_camera_is_not_sent_later(hass, control) -> None:
    with patch("custom_components.aiwit.local.manager.COMMAND_WAKE_TIMEOUT", 0.05):
        await fails(press(hass), "offline")
    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, "RING"))
    await settle(hass)
    assert control.formats == 0


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"err_no": -3}, "busy"),
        ({"err_no": -1}, "failed"),
        ({"ret": -1}, "failed"),
        ({"info": None}, "failed"),
        ({"info": {"tf_volume": 0, "tf_free_space": 0}}, "no_card"),
    ],
)
async def test_failure_is_shown(hass, control, answer, error) -> None:
    control.connected = True
    call = press(hass)
    await until(lambda: control.formats)
    control.kwargs["on_card_formatted"](UID, {**DONE, **answer})
    await fails(call, error)


async def test_missing_answer_is_shown(hass, control, local_entry) -> None:
    control.connected = True
    with patch("custom_components.aiwit.coordinator.FORMAT_TIMEOUT", 0.05):
        await fails(press(hass), "unconfirmed")
    control.kwargs["on_card_formatted"](UID, DONE)
    assert storage(local_entry) == (7385, 7385)


async def test_unload_gives_the_request_up(hass, control, local_entry) -> None:
    call = press(hass)
    await until(lambda: control.wakes)
    assert await hass.config_entries.async_unload(local_entry.entry_id)
    with pytest.raises(HomeAssistantError) as raised:
        await call
    assert raised.value.translation_key == "entry_unloaded"
    assert control.formats == 0


async def test_cloud_formats_like_the_app(hass, client) -> None:
    request = {"cmd": "tf-format", "udid": "app-udid", "peer": UID}
    with patch("custom_components.aiwit.coordinator.FORMAT_PING_INTERVAL", 0.01):
        call = press(hass)
        await until(lambda: any(m["cmd"] == "ping" for m in client.sent))
    assert client.sent[0] == request
    client._handle_message({"cmd": "tf-format", "err_no": 0})
    await asyncio.sleep(0.05)
    assert not call.done()
    client._handle_message({"cmd": "tf-format", "udid": UID, "err_no": 0, "info": INFO})
    await call
    assert client.sent.count(request) == 1
    pings = len(client.sent)
    await asyncio.sleep(0.05)
    assert len(client.sent) == pings


async def test_cloud_refusal_and_lost_connection_are_shown(hass, client) -> None:
    call = press(hass)
    await until(lambda: client.sent)
    client._handle_message({"cmd": "tf-format", "err_no": -1, "err_txt": "no"})
    await fails(call, "failed")
    client._sock = None
    await fails(press(hass), "offline")


@pytest.mark.parametrize("watched", [False, True])
async def test_wake_for_a_format_starts_no_video(hass, control, local_entry, watched) -> None:
    hub = local_entry.runtime_data.local.hub
    call = press(hass)
    await until(lambda: control.wakes)
    assert not control.streams
    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, "WIFI"))
    await until(lambda: control.formats)
    assert control.streams
    hub.viewer_count = int(watched)
    for second in range(1, 31):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=second))
        await asyncio.sleep(0)
    assert (control.ended, control.wakes, hub.aborted) == (0, 1, 0)
    control.kwargs["on_card_formatted"](UID, DONE)
    await call
    assert (control.ended, control.wakes) == (1, 2 if watched else 1)


async def test_viewer_who_waits_for_the_camera_gets_video(hass, control, local_entry) -> None:
    call = press(hass)
    await until(lambda: not control.streams)
    local_entry.runtime_data.local.request_wake()
    assert control.streams
    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, "WIFI"))
    await until(lambda: control.formats)
    control.kwargs["on_card_formatted"](UID, DONE)
    await call
    assert control.ended == 0


async def test_video_returns_after_a_failed_wake(hass, control) -> None:
    with patch("custom_components.aiwit.local.manager.COMMAND_WAKE_TIMEOUT", 0.05):
        await fails(press(hass), "offline")
    assert control.streams

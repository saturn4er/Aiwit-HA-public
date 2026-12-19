"""A sleeping camera is woken without video for a change of its settings."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_get_persistent_notifications,
)
from test_full_local import settle, state
from test_motion import is_pending, set_delay, shown, turn
from test_ring_volume import KEY, attributes, change, until


@pytest.fixture
def entry():
    return make_entry(LOCAL_OPTIONS, data={**ENTRY_DATA, "local_udid": UID})


@pytest.fixture
async def control(hass, entry) -> fakes.ControlServer:
    """An asleep camera whose motion detection is off."""
    await setup(hass, entry)
    control = fakes.ControlServer.last()
    control.kwargs["on_properties"](UID, {"PIR": 0, "ring_volume": 56})
    await settle(hass)
    return control


async def after(hass, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await asyncio.sleep(0.01)


def register(control, wakeup_type: str = "WIFI") -> None:
    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, wakeup_type))


def confirm(control, key: str, value: int, ok: bool = True) -> None:
    control.kwargs["on_property_set"](UID, {key: value}, ok)


async def fail_wake(hass) -> None:
    await after(hass, 3)
    await after(hass, 65)
    await until(lambda: async_get_persistent_notifications(hass))


@pytest.mark.parametrize("ok", [True, False])
async def test_change_is_applied_in_a_session_without_video(hass, control, ok) -> None:
    await turn(hass, True)
    assert (control.wakes, is_pending(hass)) == (0, [True, True])
    await after(hass, 3)
    assert (control.wakes, control.streams) == (1, False)
    assert (shown(hass)[0], is_pending(hass)) == ("on", [True, True])

    register(control)
    await until(lambda: control.properties == [("PIR", 256)])
    assert (control.ended, control.streams) == (0, True)
    assert (shown(hass)[0], is_pending(hass)) == ("on", [True, True])
    confirm(control, "PIR", 256, ok)
    await until(lambda: control.ended)
    assert control.ended == 1
    control.connected = False
    control.kwargs["on_disconnect"](UID)
    await settle(hass)
    assert (shown(hass)[0], is_pending(hass)) == ("on" if ok else "off", [False, False])
    await after(hass, 65)
    assert (control.wakes, control.ended) == (1, 1)
    assert len(async_get_persistent_notifications(hass)) == (0 if ok else 1)


async def test_quick_changes_share_one_wake(hass, control) -> None:
    for value in (40, 35, 30):
        await change(hass, value)
        await after(hass, 1)
    await turn(hass, True)
    await set_delay(hass, 7)
    assert control.wakes == 0
    await after(hass, 3)
    assert control.wakes == 1
    register(control)
    await until(lambda: control.properties and control.volumes)
    assert (control.volumes, control.properties) == ([30], [("PIR", 1792)])
    confirm(control, "ring_volume", 30)
    await asyncio.sleep(0.02)
    assert control.ended == 0
    confirm(control, "PIR", 1792)
    await until(lambda: control.ended)
    await settle(hass)
    assert (state(hass, "number", KEY), shown(hass)) == ("30", ("on", "7"))


async def test_change_during_the_wake_starts_its_time_again(hass, control) -> None:
    await change(hass, 40)
    await after(hass, 3)
    await change(hass, 30)
    await after(hass, 3)
    assert (control.wakes, control.streams) == (2, False)
    register(control)
    await until(lambda: control.volumes == [30])


async def test_failed_wake_keeps_the_change_for_the_next_session(hass, control) -> None:
    await turn(hass, True)
    await fail_wake(hass)
    (notice,) = async_get_persistent_notifications(hass).values()
    assert "did not wake up" in notice["message"]
    assert (shown(hass)[0], is_pending(hass)) == ("on", [True, True])
    assert control.streams
    await after(hass, 200)
    assert control.wakes == 1

    register(control, "RING")
    await until(lambda: control.properties == [("PIR", 256)])
    assert async_get_persistent_notifications(hass) == {}
    confirm(control, "PIR", 256)
    await settle(hass)
    assert (shown(hass)[0], is_pending(hass)) == ("on", [False, False])
    assert control.ended == 0


async def test_notice_goes_away_with_the_change(hass, control) -> None:
    await turn(hass, True)
    await fail_wake(hass)
    await turn(hass, False)
    assert async_get_persistent_notifications(hass) == {}


async def test_known_value_wakes_nothing(hass, control) -> None:
    await change(hass, 56)
    await turn(hass, False)
    await turn(hass, True)
    await turn(hass, False)
    await after(hass, 3)
    assert control.wakes == 0
    assert not attributes(hass)["pending"]


async def test_change_that_is_taken_back_stops_the_wake(hass, control) -> None:
    await change(hass, 40)
    await after(hass, 3)
    await change(hass, 56)
    assert (control.wakes, control.cancelled) == (1, 1)
    register(control)
    assert (control.volumes, control.ended) == ([], 1)


async def test_viewer_gets_video_after_the_change(hass, control, entry) -> None:
    await change(hass, 40)
    await after(hass, 3)
    register(control)
    await until(lambda: control.volumes)
    entry.runtime_data.local.hub.viewer_count = 1
    confirm(control, "ring_volume", 40)
    await until(lambda: control.ended)
    assert (control.wakes, control.streams) == (2, True)


@pytest.mark.parametrize("joins", ["before", "during"])
async def test_viewer_of_the_same_wake_gets_video(hass, control, entry, joins) -> None:
    local = entry.runtime_data.local
    await change(hass, 40)
    if joins == "before":
        local.request_wake()
        control.is_waking = True
        await after(hass, 3)
    else:
        await after(hass, 3)
        local.request_wake()
    assert (control.wakes, control.streams) == (2, True)
    register(control)
    await until(lambda: control.volumes == [40])
    confirm(control, "ring_volume", 40)
    await settle(hass)
    assert control.ended == 0


async def test_unload_gives_the_wake_up(hass, control, entry) -> None:
    await change(hass, 40)
    await after(hass, 3)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await after(hass, 65)
    assert control.wakes == 1
    assert async_get_persistent_notifications(hass) == {}

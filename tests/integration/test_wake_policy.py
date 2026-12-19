"""When the camera is woken and when it is sent back to sleep."""

from __future__ import annotations

from unittest.mock import Mock

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.camera import async_get_image, async_get_stream_source
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.aiwit.const import DOMAIN


@pytest.fixture
def watch_options() -> dict:
    return {}


@pytest.fixture
async def entry(hass, watch_options):
    entry = make_entry({**LOCAL_OPTIONS, "event_pictures": False, **watch_options}, data={**ENTRY_DATA, "local_udid": UID})
    await setup(hass, entry)
    return entry


@pytest.fixture
def control(entry) -> fakes.ControlServer:
    return fakes.ControlServer.last()


@pytest.fixture
def hub(entry) -> fakes.VideoHub:
    """The hub of a camera that sends video."""
    hub = fakes.RtspServer.last().args[0]
    hub.is_live = True
    return hub


@pytest.fixture
def camera_id(hass, entry) -> str:
    return er.async_get(hass).async_get_entity_id("camera", DOMAIN, f"{UID}_camera")


@pytest.fixture
def wait(hass, freezer: FrozenDateTimeFactory):
    async def _wait(seconds: int) -> None:
        for _ in range(seconds):
            freezer.tick(1)
            async_fire_time_changed(hass)
            await hass.async_block_till_done()

    return _wait


def hello(control: fakes.ControlServer, wakeup_type: str | None = None) -> None:
    control.kwargs["on_hello"](fakes.CameraHello(UID, wakeup_type))


async def test_only_an_rtsp_client_wakes_the_camera(hass, control, camera_id) -> None:
    assert await async_get_stream_source(hass, camera_id) == (
        "rtsp://127.0.0.1:8654/aiwit"
    )
    with pytest.raises(HomeAssistantError):
        await async_get_image(hass, camera_id)
    assert control.wakes == 0

    fakes.RtspServer.last().kwargs["on_demand"]()
    assert control.wakes == 1


async def test_session_ends_after_the_grace_period(control, wait) -> None:
    hello(control, "RING")
    await wait(29)
    assert control.ended == 0
    await wait(1)
    assert control.ended == 1
    control.kwargs["on_disconnect"](UID)
    await wait(60)
    assert control.ended == 1


async def test_sleep_is_requested_until_the_camera_disconnects(
    control, hub, wait
) -> None:
    hello(control, "RING")
    await wait(30)
    assert control.ended == 1
    await wait(5)
    assert control.ended == 2
    hub.viewer_count = 1
    await wait(10)
    assert control.ended == 2
    hub.viewer_count = 0
    await wait(35)
    assert control.ended == 4
    control.kwargs["on_disconnect"](UID)
    await wait(10)
    assert control.ended == 4


async def test_session_lasts_while_someone_watches(control, hub, wait) -> None:
    hello(control)
    await wait(20)
    hub.viewer_count = 1
    await wait(90)
    assert control.ended == 0
    hub.viewer_count = 0
    await wait(29)
    assert control.ended == 0
    await wait(1)
    assert control.ended == 1


async def test_open_view_between_retries_keeps_the_session(
    hass, control, hub, camera_id, wait
) -> None:
    entity = hass.data["camera"].get_entity(camera_id)
    entity.stream = Mock(available=False)
    entity.stream.outputs.return_value = {"hls": object()}
    hello(control)
    await wait(60)
    assert control.ended == 0
    entity.stream.outputs.return_value = {}
    await wait(30)
    assert control.ended == 1
    entity.stream = None


@pytest.mark.parametrize("restart", ["hello", "demand"])
async def test_grace_period_restarts(control, wait, restart) -> None:
    hello(control)
    await wait(20)
    if restart == "hello":
        hello(control, "PIR")
    else:
        fakes.RtspServer.last().kwargs["on_demand"]()
    await wait(29)
    assert control.ended == 0
    await wait(1)
    assert control.ended == 1


async def test_no_session_is_ended_after_disconnect_or_unload(
    hass, entry, control, wait
) -> None:
    hello(control)
    control.kwargs["on_disconnect"](UID)
    await wait(40)
    hello(control)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await wait(40)
    assert control.ended == 0


def demand() -> None:
    fakes.RtspServer.last().kwargs["on_demand"]()


limit = pytest.mark.parametrize("watch_options", [{"max_watch_minutes": 2}])


@pytest.fixture
def watch(control, hub, wait):
    """Let a viewer wake the camera and reach the limit of two minutes."""

    async def _watch() -> None:
        hub.viewer_count = 1
        demand()
        hello(control, "WIFI")
        await wait(119)
        assert control.ended == 0
        await wait(1)
        assert control.ended == 1
        control.kwargs["on_disconnect"](UID)

    return _watch


@limit
async def test_watch_limit_holds_until_the_viewers_leave(
    control, hub, wait, watch
) -> None:
    await watch()
    for _ in range(3):
        hub.viewer_count = 0
        await wait(65)
        hub.viewer_count = 1
        demand()
        await wait(1)
    assert control.wakes == 1

    hub.viewer_count = 0
    await wait(90)
    demand()
    assert control.wakes == 2
    hello(control, "WIFI")
    hub.viewer_count = 1
    await wait(118)
    assert control.ended == 1
    await wait(2)
    assert control.ended == 2


@limit
async def test_short_drops_do_not_restart_the_watch_limit(control, hub, wait) -> None:
    hub.viewer_count = 1
    hello(control, "RING")
    for _ in range(11):
        await wait(5)
        hub.viewer_count = 0
        await wait(5)
        hub.viewer_count = 1
        demand()
    await wait(9)
    assert control.ended == 0
    await wait(1)
    assert control.ended == 1


@limit
async def test_watch_limit_counts_from_the_first_viewer(control, hub, wait) -> None:
    hello(control, "PIR")
    await wait(20)
    hub.viewer_count = 1
    await wait(119)
    assert control.ended == 0
    await wait(1)
    assert control.ended == 1


@limit
async def test_visitor_is_shown_after_the_watch_limit(control, wait, watch) -> None:
    await watch()
    for count, wakeup_type in enumerate(("RING", "PIR"), 2):
        hello(control, wakeup_type)
        await wait(118)
        assert control.ended == count - 1
        await wait(2)
        assert control.ended == count
    demand()
    assert control.wakes == 1


@limit
@pytest.mark.parametrize("wakeup_type", ["RING", "PIR"])
async def test_visitor_restarts_a_running_watch(
    control, hub, wait, wakeup_type
) -> None:
    hub.viewer_count = 1
    demand()
    hello(control, "WIFI")
    await wait(110)
    hello(control, wakeup_type)
    await wait(119)
    assert control.ended == 0
    await wait(1)
    assert control.ended == 1


@limit
async def test_late_wake_up_ends_after_the_watch_limit(control, wait, watch) -> None:
    await watch()
    hello(control, "WIFI")
    await wait(1)
    assert control.ended == 2


@pytest.mark.parametrize("watch_options", [{"max_watch_minutes": 0}])
async def test_watch_limit_can_be_disabled(control, hub, wait) -> None:
    hub.viewer_count = 1
    hello(control)
    await wait(1500)
    assert control.ended == 0


async def test_watch_limit_defaults_to_ten_minutes(hass, entry) -> None:
    options = {k: v for k, v in entry.options.items() if k != "max_watch_minutes"}
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.config_entries.async_reload(entry.entry_id)
    local = entry.runtime_data.local
    assert local._max_watch_minutes == 10


async def test_watched_session_without_video_ends_and_is_not_restarted(
    control, hub, wait
) -> None:
    on_demand = fakes.RtspServer.last().kwargs["on_demand"]
    assert on_demand()
    hub.is_live = False
    hub.viewer_count = 1
    hello(control, "WIFI")
    await wait(19)
    assert (control.ended, hub.aborted) == (0, 0)
    await wait(1)
    assert (control.ended, hub.aborted) == (1, 1)

    hub.viewer_count = 0
    await wait(5)
    assert control.ended == 2
    control.kwargs["on_disconnect"](UID)
    for _ in range(8):
        await wait(10)
        assert on_demand() is False
    assert control.wakes == 1

    await wait(5)
    assert on_demand()
    assert control.wakes == 2


async def test_video_that_stops_ends_a_watched_session(control, hub, wait) -> None:
    hub.viewer_count = 1
    hello(control, "WIFI")
    await wait(60)
    assert control.ended == 0
    hub.is_live = False
    await wait(20)
    assert control.ended == 1


async def test_visitor_may_be_watched_after_a_failed_session(control, hub, wait) -> None:
    on_demand = fakes.RtspServer.last().kwargs["on_demand"]
    hub.is_live = False
    hub.viewer_count = 1
    hello(control, "WIFI")
    await wait(20)
    control.kwargs["on_disconnect"](UID)
    assert on_demand() is False
    hello(control, "RING")
    assert on_demand()
    hub.is_live = True
    await wait(60)
    assert control.ended == 1


@pytest.mark.parametrize("wakeup_type", ["PIR", "RING"])
async def test_visit_without_video_is_replaced_by_a_requested_wake(
    control, hub, wait, wakeup_type
) -> None:
    hub.is_live = False
    hub.viewer_count = 1
    hello(control, wakeup_type)
    await wait(7)
    assert (control.ended, control.wakes) == (0, 0)
    await wait(2)
    assert (control.ended, control.wakes, hub.aborted) == (1, 1, 0)
    control.kwargs["on_disconnect"](UID)
    hello(control, "WIFI")
    await wait(19)
    assert control.ended == 1
    await wait(1)
    assert (control.ended, control.wakes, hub.aborted) == (2, 1, 1)

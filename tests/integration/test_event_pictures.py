"""Pictures of ring and motion in full-local mode."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.camera import async_get_image as async_get_still
from homeassistant.components.image import async_get_image
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.aiwit.const import DOMAIN
from custom_components.aiwit.local.snapshot_view import DATA_SNAPSHOT_SINK

PACKET = fakes.VideoPacket(b"x", 0, True)


@pytest.fixture
def options() -> dict:
    return {}


@pytest.fixture
async def entry(hass, options, tmp_path):
    entry = make_entry(
        {**LOCAL_OPTIONS, "thumbnail_path": str(tmp_path), **options},
        data={**ENTRY_DATA, "local_udid": UID},
    )
    await setup(hass, entry)
    return entry


@pytest.fixture
def control(entry) -> fakes.ControlServer:
    return fakes.ControlServer.last()


@pytest.fixture
def hub(entry) -> fakes.VideoHub:
    return fakes.RtspServer.last().args[0]


@pytest.fixture
def wait(hass, freezer: FrozenDateTimeFactory):
    async def _wait(seconds: int) -> None:
        for _ in range(seconds):
            freezer.tick(1)
            async_fire_time_changed(hass)
            await hass.async_block_till_done()

    return _wait


@pytest.fixture(autouse=True)
def _decoder():
    async def _decode(_hass, keyframe: bytes) -> bytes:
        return b"jpeg of " + keyframe

    with (
        patch("custom_components.aiwit.local.manager.async_to_jpeg", _decode),
        patch("custom_components.aiwit.camera.async_to_jpeg", _decode),
    ):
        yield


def entity(hass, platform: str, key: str) -> str:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{UID}_{key}")


def picture(hass):
    return hass.states.get(entity(hass, "image", "last_event_image"))


def hello(control: fakes.ControlServer, wakeup_type: str) -> None:
    control.kwargs["on_hello"](fakes.CameraHello(UID, wakeup_type))


def stream(hub: fakes.VideoHub, keyframe: bytes) -> None:
    hub.last_keyframe = None

    def _push(_pkt) -> None:
        hub.last_keyframe = keyframe
        hub.is_live = True

    with patch.object(hub, "push", _push):
        fakes.MediaReceiver.last().kwargs["on_video"](PACKET)


async def replace_session(control, hub) -> None:
    control.kwargs["on_disconnect"](UID)
    hello(control, "WIFI")


@pytest.mark.parametrize(("wakeup_type", "kind"), [("RING", "ring"), ("PIR", "pir")])
async def test_camera_that_uploads_nothing_is_woken_for_a_picture(
    hass, control, hub, wait, tmp_path, wakeup_type, kind
) -> None:
    events = async_capture_events(hass, "aiwit_thumbnail_ready")
    assert picture(hass).state == "unknown"
    started = dt_util.utcnow()
    hello(control, wakeup_type)
    await wait(34)
    assert (control.ended, control.wakes) == (0, 0)
    await wait(1)
    assert (control.ended, control.wakes) == (1, 1)
    await replace_session(control, hub)
    stream(hub, b"dark")
    await wait(2)
    assert events == []
    stream(hub, b"good")
    await wait(1)
    assert control.ended == 2

    await wait(2)
    state = picture(hass)
    assert dt_util.parse_datetime(state.state) == started
    assert state.attributes["event_type"] == kind
    assert state.attributes["picture_taken"] > started
    assert (await async_get_image(hass, state.entity_id)).content == b"jpeg of good"
    camera_id = entity(hass, "camera", "camera")
    assert (await async_get_still(hass, camera_id)).content == b"jpeg of good"
    (event,) = events
    assert event.data["event_type"] == kind
    assert Path(event.data["image_path"]).read_bytes() == b"jpeg of good"
    assert len(list(tmp_path.glob("*.jpg"))) == len(list(tmp_path.glob("*.*"))) == 2


def upload(hass, when, jpeg: bytes = b"snapshot-jpeg", zone: int = 2) -> None:
    """Deliver the upload of the event at `when`, named in the camera's zone."""
    _, on_picture = hass.data[DATA_SNAPSHOT_SINK]
    named = (when + timedelta(hours=zone)).replace(tzinfo=None, microsecond=0)
    on_picture(UID, named, jpeg)


@pytest.mark.parametrize("seconds", [10, 15, 21, 29])
async def test_upload_becomes_the_event_picture(
    hass, control, hub, wait, seconds
) -> None:
    started = dt_util.utcnow()
    hello(control, "RING")
    await wait(seconds)
    assert (control.ended, control.wakes) == (0, 0)
    upload(hass, started)
    await wait(2)

    state = picture(hass)
    assert dt_util.parse_datetime(state.state) == started
    assert state.attributes["event_type"] == "ring"
    assert (await async_get_image(hass, state.entity_id)).content == b"snapshot-jpeg"
    await wait(1)
    assert control.ended == 1
    control.kwargs["on_disconnect"](UID)
    await wait(60)
    assert control.wakes == 0


async def test_upload_does_not_end_a_watched_session(hass, control, hub, wait) -> None:
    hub.viewer_count = 1
    hub.is_live = True
    started = dt_util.utcnow()
    hello(control, "RING")
    await wait(10)
    upload(hass, started)
    await wait(40)
    assert (control.ended, control.wakes) == (0, 0)


async def test_upload_after_the_disconnect_is_kept(hass, control, wait) -> None:
    started = dt_util.utcnow()
    hello(control, "PIR")
    await wait(12)
    control.kwargs["on_disconnect"](UID)
    await wait(4)
    upload(hass, started)
    await wait(30)
    assert picture(hass).attributes["event_type"] == "pir"
    assert (control.ended, control.wakes) == (0, 0)


async def test_camera_that_leaves_without_an_upload_is_woken(control, wait) -> None:
    hello(control, "RING")
    await wait(12)
    control.kwargs["on_disconnect"](UID)
    await wait(4)
    assert control.wakes == 0
    await wait(1)
    assert control.wakes == 1


async def test_upload_before_the_requested_session_calls_it_off(
    hass, control, hub, wait
) -> None:
    started = dt_util.utcnow()
    hello(control, "RING")
    await wait(35)
    assert (control.ended, control.wakes) == (1, 1)
    control.kwargs["on_disconnect"](UID)
    upload(hass, started)
    assert control.cancelled == 1
    hello(control, "WIFI")
    await wait(3)
    assert control.ended == 2


async def test_upload_during_the_requested_session_ends_it(
    hass, control, hub, wait
) -> None:
    started = dt_util.utcnow()
    hello(control, "RING")
    await wait(35)
    await replace_session(control, hub)
    await wait(2)
    upload(hass, started)
    await wait(3)
    assert control.ended == 2
    state = picture(hass)
    assert (await async_get_image(hass, state.entity_id)).content == b"snapshot-jpeg"


async def test_viewer_keeps_the_wake_that_an_upload_made_needless(
    hass, control, hub, wait
) -> None:
    started = dt_util.utcnow()
    hello(control, "RING")
    await wait(35)
    fakes.RtspServer.last().kwargs["on_demand"]()
    await replace_session(control, hub)
    upload(hass, started)
    await wait(20)
    assert (control.ended, control.cancelled) == (1, 0)


async def test_upload_replaces_the_frame_of_the_same_event(
    hass, control, hub, wait
) -> None:
    events = async_capture_events(hass, "aiwit_thumbnail_ready")
    hub.viewer_count = 1
    started = dt_util.utcnow()
    hello(control, "RING")
    stream(hub, b"dark")
    await wait(2)
    stream(hub, b"good")
    await wait(3)
    before = picture(hass)
    assert (await async_get_image(hass, before.entity_id)).content == b"jpeg of good"
    upload(hass, started)
    await wait(2)
    after = picture(hass)
    assert (await async_get_image(hass, after.entity_id)).content == b"snapshot-jpeg"
    assert after.state != before.state
    assert after.attributes["event_time"] == started
    assert len(events) == 1


async def test_upload_of_no_known_event_is_ignored(hass, control, wait) -> None:
    started = dt_util.utcnow()
    hello(control, "RING")
    await wait(10)
    upload(hass, started - timedelta(seconds=40))
    await wait(2)
    assert picture(hass).state == "unknown"


@pytest.mark.parametrize("options", [{"event_pictures": False}])
async def test_uploads_are_dropped_when_event_pictures_are_off(hass, entry) -> None:
    """The camera may still upload: the pictures come here and are dropped."""
    assert fakes.SnapshotServer in fakes.FakeServer.running_types()
    assert "britain.oss-eu-west-1.aliyuncs.com" in fakes.DnsServer.last().kwargs["hosts"]
    assert not fakes.ControlServer.last().uploads
    started = dt_util.utcnow()
    hello(fakes.ControlServer.last(), "RING")
    upload(hass, started)
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator.devices[UID].image_bytes is None
    assert not fakes.ControlServer.last().uploads


async def test_viewer_keeps_the_session_after_the_picture(control, hub, wait) -> None:
    hub.viewer_count = 1
    hello(control, "RING")
    await wait(8)
    await replace_session(control, hub)
    stream(hub, b"dark")
    await wait(2)
    stream(hub, b"good")
    await wait(30)
    assert control.ended == 1


async def test_plain_live_view_is_no_event_picture(hass, control, hub, wait) -> None:
    hub.viewer_count = 1
    hello(control, "WIFI")
    stream(hub, b"dark")
    await wait(2)
    stream(hub, b"good")
    await wait(3)
    assert picture(hass).state == "unknown"


async def test_motion_in_the_interval_keeps_the_old_picture_with_its_time(
    hass, control, hub, wait
) -> None:
    hello(control, "PIR")
    await wait(35)
    await replace_session(control, hub)
    stream(hub, b"dark")
    await wait(2)
    stream(hub, b"good")
    await wait(3)
    control.kwargs["on_disconnect"](UID)
    before = picture(hass).state
    assert before != "unknown"

    hello(control, "PIR")
    await wait(34)
    assert (control.wakes, control.ended) == (1, 2)
    control.kwargs["on_disconnect"](UID)
    hub.viewer_count = 1
    hello(control, "WIFI")
    stream(hub, b"dark")
    await wait(2)
    stream(hub, b"later")
    await wait(3)
    assert picture(hass).state == before


@pytest.mark.parametrize("options", [{"event_pictures": False}])
async def test_wake_for_a_picture_can_be_turned_off(control, wait) -> None:
    hello(control, "RING")
    await wait(29)
    assert (control.ended, control.wakes) == (0, 0)


@pytest.mark.parametrize("delay", [5, 30, 55])
async def test_camera_has_a_minute_to_answer_the_wake(hass, control, hub, wait, delay) -> None:
    hello(control, "RING")
    await wait(35)
    control.kwargs["on_disconnect"](UID)
    await wait(delay)
    hello(control, "WIFI")
    stream(hub, b"dark")
    await wait(2)
    stream(hub, b"good")
    await wait(2)
    assert picture(hass).attributes["event_type"] == "ring"
    assert control.ended == 2


async def test_session_for_an_expired_event_ends(hass, control, wait) -> None:
    hello(control, "RING")
    await wait(35)
    control.kwargs["on_disconnect"](UID)
    await wait(57)
    hello(control, "WIFI")
    await wait(8)
    assert control.ended == 2


async def test_late_upload_of_a_ring_leaves_the_next_session_alone(
    hass, control, wait
) -> None:
    ring = dt_util.utcnow()
    hello(control, "RING")
    await wait(12)
    control.kwargs["on_disconnect"](UID)
    await wait(3)
    motion = dt_util.utcnow()
    hello(control, "PIR")
    await wait(2)
    upload(hass, ring)
    await wait(10)
    assert picture(hass).attributes["event_type"] == "ring"
    assert (control.ended, control.wakes) == (0, 0)
    upload(hass, motion, b"motion-jpeg")
    await wait(3)
    assert picture(hass).attributes["event_type"] == "pir"
    assert (control.ended, control.wakes) == (1, 0)


async def test_motion_after_a_late_ring_upload_still_gets_a_wake(
    hass, control, wait
) -> None:
    ring = dt_util.utcnow()
    hello(control, "RING")
    await wait(12)
    hello(control, "PIR")
    upload(hass, ring)
    await wait(35)
    assert (control.ended, control.wakes) == (1, 1)

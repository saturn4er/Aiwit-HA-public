"""Live view through the vendor cloud, with a fake message socket and relay."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from conftest import UID, make_entry, setup
import fakes
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.camera import async_get_stream_source
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from test_full_local import settle

from custom_components.aiwit.const import DOMAIN

SESSION = {
    "cmd": "wakeup",
    "err_no": 0,
    "peer": UID,
    "ip": "192.0.2.20",
    "video_port": 40001,
    "audio_port": 40002,
    "speak_port": 40003,
    "pk": "0123456789abcdef",
}


class Cloud:
    """The vendor's message socket."""

    def __init__(self, client) -> None:
        self.client = client
        self.sent: list[dict] = []
        client._send = self.sent.append

    def push(self, message: dict) -> None:
        self.client._handle_message(message)

    def count(self, cmd: str) -> int:
        return sum(message["cmd"] == cmd for message in self.sent)


@pytest.fixture(autouse=True)
def _no_thumbnail_delay():
    base = "custom_components.aiwit.coordinator"
    with (
        patch(f"{base}.THUMBNAIL_FETCH_DELAY", 0),
        patch(f"{base}.THUMBNAIL_RETRY_DELAY", 0),
    ):
        yield


@pytest.fixture
def options() -> dict:
    return {}


@pytest.fixture
async def entry(hass, options):
    entry = make_entry(options)
    await setup(hass, entry)
    return entry


@pytest.fixture
def wait(hass, freezer: FrozenDateTimeFactory):
    async def _wait(seconds: int) -> None:
        for _ in range(seconds):
            freezer.tick(1)
            async_fire_time_changed(hass)
            await hass.async_block_till_done(wait_background_tasks=True)

    return _wait


@pytest.fixture
async def cloud(hass, cloud, entry, freezer) -> Cloud:
    socket = Cloud(entry.runtime_data.client)
    socket.push({"cmd": "device-state", "udid": UID, "state": 2})
    await settle(hass)
    return socket


@pytest.fixture
def rtsp(cloud) -> fakes.RtspServer:
    return fakes.RtspServer.last()


def relays() -> list[fakes.RelayViewer]:
    return [s for s in fakes.FakeServer.created if isinstance(s, fakes.RelayViewer)]


async def open_view(rtsp, cloud, wait) -> fakes.RelayViewer:
    rtsp.args[0].viewer_count = 1
    rtsp.kwargs["on_demand"]()
    await wait(1)
    cloud.push(SESSION)
    await wait(1)
    return relays()[-1]


async def test_only_a_viewer_wakes_the_camera(hass, cloud, rtsp, wait) -> None:
    camera_id = er.async_get(hass).async_get_entity_id("camera", DOMAIN, f"{UID}_camera")
    assert await async_get_stream_source(hass, camera_id) == "rtsp://127.0.0.1:8700/aiwit"
    await wait(30)
    assert cloud.sent == []

    relay = await open_view(rtsp, cloud, wait)
    assert cloud.count("wakeup") == 1
    assert relay.running
    assert relay.kwargs["host"] == "192.0.2.20"
    ports = [relay.kwargs[f"{kind}_port"] for kind in ("video", "audio", "speak")]
    assert ports == [40001, 40002, 40003]

    relay.kwargs["on_video"](fakes.VideoPacket(b"\x65", 0, True))
    assert hass.states.get(camera_id).state == "streaming"


async def test_sound_goes_to_the_stream(cloud, rtsp, wait) -> None:
    assert rtsp.kwargs["audio"]
    relay = await open_view(rtsp, cloud, wait)
    relay.kwargs["on_audio"]("sound")
    assert rtsp.args[0].sounds == ["sound"]


async def test_sessions_share_the_timeline_and_the_format_report(cloud, rtsp, wait) -> None:
    first = await open_view(rtsp, cloud, wait)
    await wait(25)
    second = await open_view(rtsp, cloud, wait)
    assert second is not first
    for name in ("timeline", "unknown_audio"):
        assert second.kwargs[name] is first.kwargs[name]


async def test_session_without_an_audio_port_has_video(cloud, rtsp, wait) -> None:
    rtsp.args[0].viewer_count = 1
    rtsp.kwargs["on_demand"]()
    await wait(1)
    with patch.object(fakes.RelayViewer, "receives_audio", False):
        cloud.push({key: SESSION[key] for key in SESSION if key != "audio_port"})
        await wait(1)
    assert relays()[-1].running
    assert relays()[-1].kwargs["audio_port"] is None
    assert rtsp.args[0].expects_audio is False

    await wait(25)
    await open_view(rtsp, cloud, wait)
    assert rtsp.args[0].expects_audio is True


@pytest.mark.parametrize("error", [OSError, OverflowError])
async def test_relay_that_cannot_be_opened_ends_the_session(cloud, rtsp, wait, error) -> None:
    fakes.FakeServer.start_error[fakes.RelayViewer] = error()
    await open_view(rtsp, cloud, wait)
    assert cloud.count("preview-finish") == 1
    fakes.FakeServer.start_error.clear()
    await wait(10)
    assert (await open_view(rtsp, cloud, wait)).running


async def test_session_that_ends_while_the_relay_opens_sends_no_pings(
    hass, entry, cloud, rtsp, wait
) -> None:
    gate = asyncio.Event()
    start = fakes.RelayViewer.start

    async def slow_start(self) -> None:
        await gate.wait()
        await start(self)

    rtsp.args[0].viewer_count = 1
    rtsp.kwargs["on_demand"]()
    await wait(1)
    with patch.object(fakes.RelayViewer, "start", slow_start):
        cloud.push(SESSION)
        for _ in range(5):
            await asyncio.sleep(0)
        unload = hass.async_create_task(hass.config_entries.async_unload(entry.entry_id))
        for _ in range(5):
            await asyncio.sleep(0)
        gate.set()
        assert await unload
        await hass.async_block_till_done()
    assert len(relays()) == 1 and not relays()[0].running
    await wait(60)
    assert cloud.count("ping") == 0
    assert cloud.count("preview-finish") == 1


async def test_session_that_starts_while_the_last_relay_opens_pings_once(
    hass, cloud, rtsp, wait
) -> None:
    gate = asyncio.Event()
    start = fakes.RelayViewer.start

    async def slow_start(self) -> None:
        await gate.wait()
        await start(self)

    live = rtsp.kwargs["on_demand"].__self__
    rtsp.args[0].viewer_count = 1
    rtsp.kwargs["on_demand"]()
    await wait(1)
    with patch.object(fakes.RelayViewer, "start", slow_start):
        cloud.push(SESSION)
        for _ in range(5):
            await asyncio.sleep(0)
        live._end_session()
        for _ in range(5):
            await asyncio.sleep(0)
        cloud.push({**SESSION, "cmd": "preview-start", "udid": UID, "wakeup_type": "RING"})
        for _ in range(5):
            await asyncio.sleep(0)
        gate.set()
        await hass.async_block_till_done()
    first, second = relays()
    assert (first.running, second.running) == (False, True)
    before = cloud.count("ping")
    for _ in range(3):
        second.last_media_at = fakes.time.monotonic()
        await wait(10)
    assert cloud.count("ping") == before + 3


async def test_pings_keep_the_session_open(cloud, rtsp, wait) -> None:
    relay = await open_view(rtsp, cloud, wait)
    for _ in range(6):
        relay.last_media_at = fakes.time.monotonic()
        await wait(10)
    assert cloud.count("ping") == 7
    assert cloud.sent[-1]["peer"] == UID
    assert cloud.count("preview-finish") == 0
    assert relay.running


async def test_session_ends_after_the_last_viewer(cloud, rtsp, wait) -> None:
    relay = await open_view(rtsp, cloud, wait)
    cloud.push({"cmd": "device-info", "udid": UID, "info": {"battery_level": 612}})
    rtsp.args[0].viewer_count = 0
    for _ in range(4):
        relay.last_media_at = fakes.time.monotonic()
        await wait(8)
    assert not relay.running
    assert cloud.count("preview-finish") == 1
    await wait(60)
    assert cloud.count("preview-finish") == 1
    assert cloud.count("wakeup") == 1


@pytest.mark.parametrize("options", [{"max_watch_minutes": 1}])
async def test_watch_limit_ends_the_session(cloud, rtsp, wait) -> None:
    relay = await open_view(rtsp, cloud, wait)
    for _ in range(12):
        relay.last_media_at = fakes.time.monotonic()
        await wait(5)
    assert not relay.running
    assert cloud.count("preview-finish") == 1
    rtsp.kwargs["on_demand"]()
    await wait(5)
    assert cloud.count("wakeup") == 1


async def test_retries_of_a_waiting_viewer_are_limited(cloud, rtsp, wait) -> None:
    rtsp.args[0].viewer_count = 1
    for _ in range(9):
        rtsp.kwargs["on_demand"]()
        await wait(1)
    assert cloud.count("wakeup") == 1
    await wait(15)
    assert cloud.count("preview-finish") == 1
    cloud.push(SESSION)
    await wait(1)
    assert relays() == []


async def test_silent_relay_is_left_and_can_be_opened_again(cloud, rtsp, wait) -> None:
    relay = await open_view(rtsp, cloud, wait)
    await wait(25)
    assert not relay.running
    assert cloud.count("preview-finish") == 1
    assert (await open_view(rtsp, cloud, wait)).running
    assert cloud.count("wakeup") == 2


async def test_waiting_viewer_joins_a_visitor_session(cloud, rtsp, wait) -> None:
    ring = {**SESSION, "cmd": "preview-start", "udid": UID, "wakeup_type": "RING"}
    cloud.push(ring)
    await wait(1)
    assert relays() == []

    rtsp.args[0].viewer_count = 1
    cloud.push(ring)
    await wait(1)
    assert relays()[-1].running
    assert cloud.count("wakeup") == 0


@pytest.mark.parametrize("how", ["unload", "stop"])
async def test_shutdown_ends_the_session(hass, entry, cloud, rtsp, wait, how) -> None:
    relay = await open_view(rtsp, cloud, wait)
    if how == "unload":
        assert await hass.config_entries.async_unload(entry.entry_id)
    else:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert not relay.running
    assert not rtsp.running
    assert cloud.count("preview-finish") == 1


async def test_status_wake_reads_the_battery_and_ends(hass, entry, cloud, wait) -> None:
    coordinator = entry.runtime_data.coordinator
    coordinator.refresh_device(UID)
    cloud.push({"cmd": "device-properties", "udid": UID, "properties": {"PIR": 3}})
    assert cloud.count("ping") == 1
    cloud.push({"cmd": "device-info", "udid": UID, "info": {"battery_level": 612}})
    await wait(1)
    assert cloud.count("preview-finish") == 1
    assert coordinator.devices[UID].battery is not None

    cloud.push({"cmd": "device-properties", "udid": UID, "properties": {"PIR": 3}})
    assert cloud.count("ping") == 1


async def test_status_wake_does_not_end_a_live_view(hass, entry, cloud, rtsp, wait) -> None:
    relay = await open_view(rtsp, cloud, wait)
    entry.runtime_data.coordinator.refresh_device(UID)
    cloud.push({"cmd": "device-info", "udid": UID, "info": {"battery_level": 612}})
    await wait(1)
    assert cloud.count("preview-finish") == 0
    assert relay.running


async def test_silent_camera_is_woken_again_a_few_times(cloud, wait) -> None:
    for seconds, wakes in ((58, 0), (4, 1), (234, 1), (8, 2), (590, 2), (10, 3), (1800, 3)):
        await wait(seconds)
        assert cloud.count("wakeup") == wakes


RING = {"cmd": "preview-start", "udid": UID, "wakeup_type": "RING"}


@pytest.mark.parametrize(
    "report",
    [
        {"cmd": "device-info", "udid": UID, "info": {"battery_level": 612}},
        {"cmd": "device-properties", "udid": UID, "properties": {"PIR": 3}},
        {"cmd": "set-property", "msg_type": "notification", "err_no": 0, "udid": UID},
        RING,
        {**RING, "wakeup_type": "PIR"},
    ],
    ids=["info", "properties", "echo", "ring", "motion"],
)
async def test_any_report_ends_the_status_retries(cloud, wait, report) -> None:
    await wait(65)
    assert cloud.count("wakeup") == 1
    cloud.push(report)
    cloud.push({"cmd": "device-state", "udid": UID, "state": 2})
    await wait(900)
    assert cloud.count("wakeup") == 1


async def test_status_retry_skips_a_camera_watched_here(cloud, rtsp, wait) -> None:
    relay = await open_view(rtsp, cloud, wait)
    for _ in range(14):
        relay.last_media_at = fakes.time.monotonic()
        await wait(5)
    assert relay.running
    assert cloud.count("wakeup") == 1


async def test_status_retry_skips_a_camera_watched_elsewhere(cloud, wait) -> None:
    cloud.push({"cmd": "device-state", "udid": UID, "state": 1})
    await wait(65)
    assert cloud.count("wakeup") == 0
    cloud.push({"cmd": "device-state", "udid": UID, "state": 2})
    await wait(240)
    assert cloud.count("wakeup") == 1


async def test_unload_cancels_the_status_retries(hass, entry, cloud, wait) -> None:
    with patch.object(cloud.client, "wakeup_device") as wake:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await wait(905)
    wake.assert_not_called()

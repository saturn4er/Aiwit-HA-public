"""Live view of one camera through the vendor cloud."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import time

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .coordinator import AiwitCoordinator
from .live import RTSP_PATH, VISITOR_WAKEUPS, LiveView
from .local.media import UnknownAudioReport, VideoTimeline
from .local.rtsp import RtspServer
from .relay import RelayViewer

_LOGGER = logging.getLogger(__name__)

# The cloud stops the video about 37 s after the last ping.
PING_INTERVAL = timedelta(seconds=10)
WAKE_INTERVAL = 10.0
WAKE_TIMEOUT = 20.0
MEDIA_TIMEOUT = 15.0


class CloudLive(LiveView):
    """Watches the camera through the vendor's relay while somebody has the stream open."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: AiwitCoordinator,
        udid: str,
        max_watch_minutes: int,
    ) -> None:
        super().__init__(hass, max_watch_minutes)
        self._client = coordinator.client
        self._coordinator = coordinator
        self._udid = udid
        self._relay: RelayViewer | None = None
        self._timeline = VideoTimeline()
        self._unknown_audio = UnknownAudioReport()
        self._relay_lock = asyncio.Lock()
        self._woken_at = float("-inf")
        self._unsub_wake: CALLBACK_TYPE | None = None
        self._unsubs: list[CALLBACK_TYPE] = []
        self._unsub_ping: CALLBACK_TYPE | None = None
        self._rtsp = RtspServer(
            self.hub, port=0, path=RTSP_PATH, on_demand=self.request_wake, audio=True
        )

    async def async_start(self) -> None:
        await self._rtsp.start()
        self.rtsp_url = f"rtsp://127.0.0.1:{self._rtsp.port}{RTSP_PATH}"
        self._unsubs = [
            self._coordinator.async_listen_relay(self._udid, self._on_relay),
            self._hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._on_stop),
        ]

    async def async_stop(self) -> None:
        while self._unsubs:
            self._unsubs.pop()()
        await self._rtsp.stop()
        self._stop_checks()
        await self._async_finish()

    async def _on_stop(self, _event: Event) -> None:
        await self.async_stop()

    @callback
    def _wake_camera(self) -> None:
        now = time.monotonic()
        if self._in_session or now - self._woken_at < WAKE_INTERVAL:
            return
        self._woken_at = now
        self._cancel_wake_timeout()
        self._unsub_wake = async_call_later(
            self._hass, WAKE_TIMEOUT, self._on_wake_timeout
        )
        self._hass.async_add_executor_job(self._client.start_live, self._udid)

    @callback
    def _cancel_wake_timeout(self) -> None:
        if self._unsub_wake:
            self._unsub_wake()
            self._unsub_wake = None

    @callback
    def _on_wake_timeout(self, _now: datetime) -> None:
        self._unsub_wake = None
        self._end_session()

    @callback
    def _on_relay(self, session: dict) -> None:
        """Join the session that answers a wake, or that a visitor started."""
        wakeup_type = session.get("wakeup_type")
        is_visitor = (wakeup_type or "").upper() in VISITOR_WAKEUPS
        if self._in_session or not (
            self._unsub_wake or (is_visitor and self._is_watched)
        ):
            return
        self._cancel_wake_timeout()
        self._client.live_devices.add(self._udid)
        self._start_session(wakeup_type)
        self._hass.async_create_task(self._async_join(session))

    async def _async_join(self, session: dict) -> None:
        async with self._relay_lock:
            if not self._in_session:
                return
            try:
                relay = RelayViewer(
                    host=session["ip"],
                    video_port=int(session["video_port"]),
                    audio_port=session.get("audio_port"),
                    speak_port=int(session["speak_port"]),
                    pk=session["pk"].encode("ascii"),
                    app_udid=self._client.udid,
                    camera_udid=self._udid,
                    socket_key=self._client.socket_key,
                    timeline=self._timeline,
                    unknown_audio=self._unknown_audio,
                    on_video=self._on_video,
                    on_audio=self.hub.push_audio,
                )
                await relay.start()
            except (KeyError, TypeError, ValueError, OverflowError, OSError) as err:
                _LOGGER.warning("Cannot open the video relay: %s", type(err).__name__)
                relay = None
            self._relay = relay
            if not self._in_session:
                return
            if relay:
                self.hub.expect_audio(relay.receives_audio)
                self._unsub_ping = async_track_time_interval(
                    self._hass, self._async_ping, PING_INTERVAL
                )
        if relay is None:
            self._end_session()
            return
        await self._hass.async_add_executor_job(self._client.ping_device, self._udid)

    async def _async_ping(self, _now: datetime) -> None:
        relay = self._relay
        if relay and time.monotonic() - relay.last_media_at > MEDIA_TIMEOUT:
            self._end_session()
            return
        await self._hass.async_add_executor_job(self._client.ping_device, self._udid)

    @callback
    def _end_session(self) -> None:
        self._in_session = False
        self._hass.async_create_task(self._async_finish())

    async def _async_finish(self) -> None:
        """Leave the relay and tell the cloud that nobody watches."""
        self._in_session = False
        self._cancel_wake_timeout()
        async with self._relay_lock:
            if self._unsub_ping:
                self._unsub_ping()
                self._unsub_ping = None
            relay, self._relay = self._relay, None
            if relay:
                await relay.stop()
        if self._udid in self._client.live_devices:
            await self._hass.async_add_executor_job(
                self._client.finish_live, self._udid
            )

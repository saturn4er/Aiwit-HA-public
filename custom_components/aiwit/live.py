"""Viewers of a live view: wake on demand, release and watch limit."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from .local.media import VideoPacket
from .local.rtsp import VideoHub

_LOGGER = logging.getLogger(__name__)

RTSP_PATH = "/aiwit"
LIVE_CHECK_INTERVAL = timedelta(seconds=1)
VIEWER_CHECK_INTERVAL = timedelta(seconds=1)
VIEWER_GRACE_CHECKS = 30
# A camera that has just woken up can miss the first request to sleep.
SLEEP_RETRY_CHECKS = 5
# go2rtc retries an open view once a minute, so only a longer silence ends a watch.
WATCH_RESET_CHECKS = 90
VISITOR_WAKEUPS = ("RING", "PIR")


class LiveView:
    """Keeps a battery camera awake only as long as somebody watches."""

    rtsp_url: str | None = None

    def __init__(self, hass: HomeAssistant, max_watch_minutes: int) -> None:
        self._hass = hass
        self._live_listeners: list[CALLBACK_TYPE] = []
        self._unsub_live_check: CALLBACK_TYPE | None = None
        self._unsub_viewer_check: CALLBACK_TYPE | None = None
        self._in_session = False
        self._checks_without_viewer = 0
        self._sleep_checks = 0
        self._max_watch_minutes = max_watch_minutes
        self._watch_checks: int | None = None
        self._watch_idle_checks = 0
        self._watch_expired = False
        self.has_waiting_viewer: Callable[[], bool] = lambda: False

        self.hub = VideoHub()

    @callback
    def request_wake(self) -> None:
        """Wake the camera for someone who wants to watch."""
        if self._watch_expired:
            return
        self._checks_without_viewer = 0
        self._start_watch()
        self._start_viewer_check()
        self._wake_camera()

    @callback
    def _wake_camera(self) -> None:
        """Ask the camera to wake up and send its video."""
        raise NotImplementedError

    @callback
    def _end_session(self) -> None:
        """Let the camera go back to sleep."""
        raise NotImplementedError

    @callback
    def _start_session(self, wakeup_type: str | None) -> None:
        """Give the session that has just started its grace period."""
        self._in_session = True
        self._checks_without_viewer = 0
        self._sleep_checks = 0
        is_visitor = (wakeup_type or "").upper() in VISITOR_WAKEUPS
        if is_visitor and self._watch_checks is not None:
            self._watch_checks = 0
        self._start_viewer_check()

    @callback
    def _start_watch(self) -> None:
        self._watch_idle_checks = 0
        if self._watch_checks is None:
            self._watch_checks = 0

    @callback
    def _end_watch(self) -> None:
        self._watch_checks = None
        self._watch_expired = False

    @callback
    def _start_viewer_check(self) -> None:
        if self._unsub_viewer_check is None:
            self._unsub_viewer_check = async_track_time_interval(
                self._hass, self._check_viewers, VIEWER_CHECK_INTERVAL
            )

    @callback
    def _check_viewers(self, _now: datetime) -> None:
        """Apply the grace period and the watch limit until the camera disconnects."""
        watched = bool(self.hub.viewer_count or self.has_waiting_viewer())
        unwatched = self._is_grace_period_over(watched)
        expired = self._is_watch_limit_reached(watched)
        if self._in_session and (unwatched or expired):
            if self._sleep_checks % SLEEP_RETRY_CHECKS == 0:
                self._end_session()
            self._sleep_checks += 1
        else:
            self._sleep_checks = 0
        if not self._in_session and self._watch_checks is None:
            self._stop_viewer_check()

    @callback
    def _is_grace_period_over(self, watched: bool) -> bool:
        """Count one check; tell whether nobody has watched for the grace period."""
        if watched:
            self._checks_without_viewer = 0
            return False
        self._checks_without_viewer += 1
        return self._checks_without_viewer >= VIEWER_GRACE_CHECKS

    @callback
    def _is_watch_limit_reached(self, watched: bool) -> bool:
        """Count one check; a watch that lasted too long is over until the viewers leave."""
        if watched:
            self._start_watch()
        elif self._watch_checks is not None:
            self._watch_idle_checks += 1
            if self._watch_idle_checks >= WATCH_RESET_CHECKS:
                self._end_watch()
        if self._watch_checks is None or not self._max_watch_minutes:
            return False
        self._watch_checks += 1
        if self._watch_checks < self._max_watch_minutes * 60:
            return False
        if not self._watch_expired:
            self._watch_expired = True
            _LOGGER.info(
                "The live view was open for %d min, the camera goes back to sleep",
                self._max_watch_minutes,
            )
        return True

    @callback
    def _stop_viewer_check(self) -> None:
        if self._unsub_viewer_check:
            self._unsub_viewer_check()
            self._unsub_viewer_check = None

    @callback
    def async_add_live_listener(self, listener: CALLBACK_TYPE) -> Callable[[], None]:
        """Call listener each time the video starts or stops."""
        self._live_listeners.append(listener)

        @callback
        def _remove() -> None:
            self._live_listeners.remove(listener)

        return _remove

    @callback
    def _stop_checks(self) -> None:
        if self._unsub_live_check:
            self._unsub_live_check()
            self._unsub_live_check = None
        self._stop_viewer_check()

    @callback
    def _on_video(self, pkt: VideoPacket) -> None:
        self.hub.push(pkt)
        if self._unsub_live_check is None:
            self._unsub_live_check = async_track_time_interval(
                self._hass, self._check_live, LIVE_CHECK_INTERVAL
            )
            self._notify_live()

    @callback
    def _check_live(self, _now: datetime) -> None:
        if self.hub.is_live or self._unsub_live_check is None:
            return
        self._unsub_live_check()
        self._unsub_live_check = None
        self._notify_live()

    @callback
    def _notify_live(self) -> None:
        for listener in list(self._live_listeners):
            listener()

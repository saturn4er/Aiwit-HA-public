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
VISIT_VIDEO_GRACE_CHECKS = 8
# A camera that has just woken up can miss the first request to sleep.
SLEEP_RETRY_CHECKS = 5
# go2rtc retries an open view once a minute, so only a longer silence ends a watch.
WATCH_RESET_CHECKS = 90
# After a live view without video nobody can wake the camera for this long.
FAILED_COOLDOWN_CHECKS = 90
VISITOR_WAKEUPS = ("RING", "PIR")


class LiveView:
    """Keeps a battery camera awake only as long as somebody watches."""

    # Checks that a watched session may last without video; None for no limit.
    _video_grace_checks: int | None = None

    rtsp_url: str | None = None

    def __init__(self, hass: HomeAssistant, max_watch_minutes: int) -> None:
        self._hass = hass
        self._live_listeners: list[CALLBACK_TYPE] = []
        self._unsub_live_check: CALLBACK_TYPE | None = None
        self._unsub_viewer_check: CALLBACK_TYPE | None = None
        self._in_session = False
        self._checks_without_viewer = 0
        self._checks_without_video = 0
        self._video_failed = False
        self._is_visit = False
        self._sleep_checks = 0
        self._max_watch_minutes = max_watch_minutes
        self._watch_checks: int | None = None
        self._watch_idle_checks = 0
        self._watch_expired = False
        self._cooldown_checks = 0
        self.has_waiting_viewer: Callable[[], bool] = lambda: False

        self.hub = VideoHub()
        # A JPEG to show until a key frame newer than the given one arrives.
        self.preview: tuple[bytes, bytes | None] | None = None

    @property
    def _is_watched(self) -> bool:
        return bool(self.hub.viewer_count or self.has_waiting_viewer())

    @property
    def _viewer_grace_checks(self) -> int:
        """Checks that a session may last without a viewer."""
        return VIEWER_GRACE_CHECKS

    def _visit_grace_checks(self, watched: bool) -> int:
        """Checks that a ring or motion may last without the video it needs."""
        return VISIT_VIDEO_GRACE_CHECKS

    @callback
    def request_wake(self) -> bool:
        """Wake the camera for someone who wants to watch; tell whether video may follow."""
        if self._watch_expired:
            self._watch_idle_checks = 0
        if self._watch_expired or self._cooldown_checks:
            return self._in_session and not self._sleep_checks
        self._checks_without_viewer = 0
        self._start_watch()
        self._start_viewer_check()
        self._wake_camera()
        return True

    @callback
    def _wake_camera(self) -> None:
        """Ask the camera to wake up and send its video."""
        raise NotImplementedError

    @callback
    def _end_session(self) -> None:
        """Let the camera go back to sleep."""
        raise NotImplementedError

    @callback
    def _wants_wake_after_visit(self) -> bool:
        """Tell whether a ring or motion needs video even if nobody watches."""
        return False

    @callback
    def _wake_after_visit(self, watched: bool) -> None:
        """Replace the session of a ring or motion by one that streams."""
        self._wake_camera()

    @callback
    def _start_session(self, wakeup_type: str | None) -> None:
        """Give the session that has just started its grace period."""
        self._in_session = True
        self._checks_without_viewer = 0
        self._checks_without_video = 0
        self._video_failed = False
        self._sleep_checks = 0
        self._is_visit = (wakeup_type or "").upper() in VISITOR_WAKEUPS
        if self._is_visit and self._watch_checks is not None:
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
        if self._cooldown_checks:
            self._cooldown_checks -= 1
        watched = self._is_watched
        unwatched = self._is_grace_period_over(watched)
        expired = self._is_watch_limit_reached(watched)
        failed = self._is_video_missing(watched)
        if self._in_session and (unwatched or expired or failed):
            if self._sleep_checks % SLEEP_RETRY_CHECKS == 0:
                self._end_session()
            self._sleep_checks += 1
        else:
            self._sleep_checks = 0
        if not (
            self._in_session or self._cooldown_checks or self._watch_checks is not None
        ):
            self._stop_viewer_check()

    @callback
    def _is_grace_period_over(self, watched: bool) -> bool:
        """Count one check; tell whether nobody has watched for the grace period."""
        if watched:
            self._checks_without_viewer = 0
            return False
        self._checks_without_viewer += 1
        return self._checks_without_viewer >= self._viewer_grace_checks

    @callback
    def _is_video_missing(self, watched: bool) -> bool:
        """Count one check; a session without the video it needs has failed until it ends."""
        if not self._in_session or self.hub.is_live:
            self._checks_without_video = 0
        else:
            self._checks_without_video += 1
        limit = (
            self._visit_grace_checks(watched)
            if self._is_visit
            else self._video_grace_checks
        )
        needed = watched or (self._is_visit and self._wants_wake_after_visit())
        if (
            needed
            and not self._video_failed
            and self._video_grace_checks
            and self._checks_without_video >= limit
        ):
            self._video_failed = True
            if self._is_visit:
                # A camera that motion woke up may only record. A wake-up makes it stream.
                self._wake_after_visit(watched)
                return True
            self._cooldown_checks = FAILED_COOLDOWN_CHECKS
            self.hub.abort_waiting()
            _LOGGER.warning(
                "The camera is awake but sent no video for %d s, it goes back to sleep",
                self._video_grace_checks,
            )
        return self._video_failed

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

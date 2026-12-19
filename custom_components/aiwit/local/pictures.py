"""Decides which picture belongs to which ring or motion, and when to wake for one."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time

RING, MOTION = "ring", "pir"
# Seconds that a picture may take, counted from the registration of the event and again
# from a requested wake.
MAX_AGE = 60.0
# Motion that goes on can turn every requested wake into another motion session.
MAX_WAKES = 3
# The name of an upload holds the second of the event, up to 2 s off the registration.
NAME_TOLERANCE = 3.0
# Zones differ by multiples of this, so the zone of the camera's clock does not matter.
_ZONE_STEP = 900


@dataclass
class _Pending:
    kind: str
    when: datetime
    deadline: float
    may_wake: bool
    wakes: int = 0


@dataclass
class _Event:
    kind: str
    when: datetime
    since: float
    uploaded: bool = False


class EventPictures:
    """The latest event that lacks a picture, and the events that may get an upload.

    A frame of the video counts only if it comes from the session of the event, or from
    the wake requested at the end of that session. An upload names its event, so it counts
    whatever has happened since.
    """

    def __init__(self, *, enabled: bool, motion_interval: float) -> None:
        self._enabled = enabled
        self._motion_interval = motion_interval
        self._last_wake = float("-inf")
        self._pending: _Pending | None = None
        self._events: list[_Event] = []
        # The event of the open session.
        self._current: _Event | None = None

    def visit(self, kind: str, when: datetime) -> None:
        """A ring or motion has opened a session."""
        now = time.monotonic()
        self._current = _Event(kind, when, now)
        self._events = [*self._recent(), self._current]
        pending = self._fresh()
        if pending is None:
            self._want(self._current)
            return
        if kind == RING:
            pending.may_wake = self._enabled
        elif pending.kind == RING:
            return
        pending.kind, pending.when, pending.deadline = kind, when, now + MAX_AGE

    def _want(self, event: _Event) -> None:
        may_wake = self._enabled and (
            event.kind == RING
            or time.monotonic() - self._last_wake >= self._motion_interval
        )
        self._pending = _Pending(
            event.kind, event.when, event.since + MAX_AGE, may_wake
        )

    def leave_event(self) -> None:
        """The session of the event is over; later video shows it only if it was asked to."""
        self._current = None
        if self._pending and not self._pending.wakes:
            self._pending = None

    @property
    def is_wanted(self) -> bool:
        """Whether an event lacks a picture."""
        return self._fresh() is not None

    @property
    def worth_a_wake(self) -> bool:
        """Whether to wake the camera for the picture even if nobody watches."""
        pending = self._fresh()
        return pending is not None and pending.may_wake and pending.wakes < MAX_WAKES

    def woken(self) -> None:
        """The camera is asked for a session with video right after the one of the event."""
        if pending := self._fresh():
            pending.wakes += 1
            self._last_wake = time.monotonic()
            pending.deadline = self._last_wake + MAX_AGE

    def take(self) -> tuple[str, datetime] | None:
        """Return the kind and time of the event that a frame of the video belongs to."""
        pending, self._pending = self._fresh(), None
        return (pending.kind, pending.when) if pending else None

    def upload(self, named: datetime) -> tuple[str, datetime] | None:
        """Return the kind and time of the event that an upload with this name belongs to."""
        events = [(_distance(event.when, named), event) for event in self._recent()]
        distance, event = min(events, key=lambda item: item[0], default=(0, None))
        if event is None or distance > NAME_TOLERANCE:
            return None
        event.uploaded = True
        if self._pending and self._pending.when == event.when:
            self._pending = None
            if self._current and not self._current.uploaded:
                self._want(self._current)
        return event.kind, event.when

    def is_uploaded(self, when: datetime) -> bool:
        """Tell whether the camera has uploaded the picture of the event at this time."""
        return any(event.uploaded for event in self._events if event.when == when)

    def _recent(self) -> list[_Event]:
        oldest = time.monotonic() - MAX_AGE
        return [event for event in self._events if event.since >= oldest]

    def _fresh(self) -> _Pending | None:
        pending = self._pending
        if pending and time.monotonic() <= pending.deadline:
            return pending
        return None


def _distance(when: datetime, named: datetime) -> float:
    """Seconds between an event and the local time in a file name, whatever its zone."""
    seconds = when.timestamp() - named.replace(tzinfo=timezone.utc).timestamp()
    return abs((seconds + _ZONE_STEP / 2) % _ZONE_STEP - _ZONE_STEP / 2)

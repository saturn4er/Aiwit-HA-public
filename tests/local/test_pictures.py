from datetime import datetime, timedelta, timezone

import pytest
from local import pictures as module
from local.pictures import MAX_AGE, MAX_WAKES, MOTION, RING, EventPictures

T0 = datetime(2026, 12, 18, 21, 39, 40, 890000, tzinfo=timezone.utc)


class Clock:
    now = 1000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(module, "time", clock)
    return clock


@pytest.fixture
def pictures(clock):
    return EventPictures(enabled=True, motion_interval=300)


def test_picture_of_the_requested_wake_belongs_to_the_event(pictures):
    pictures.visit(RING, T0)
    assert pictures.worth_a_wake
    pictures.woken()
    pictures.leave_event()
    assert pictures.take() == (RING, T0)
    assert pictures.take() is None
    assert not pictures.worth_a_wake


def test_later_session_is_not_a_picture_of_the_event(pictures):
    pictures.visit(MOTION, T0)
    pictures.leave_event()
    assert pictures.take() is None


def test_old_event_gets_no_picture(pictures, clock):
    pictures.visit(RING, T0)
    pictures.woken()
    clock.now += MAX_AGE + 1
    assert pictures.take() is None


def test_motion_wakes_once_per_interval_and_a_ring_always(pictures, clock):
    for after, kind, expected in (
        (0, MOTION, True),
        (299, MOTION, False),
        (0, RING, True),
        (300, MOTION, True),
    ):
        clock.now += after
        pictures.visit(kind, T0)
        assert pictures.worth_a_wake is expected
        if expected:
            pictures.woken()
        assert pictures.take() == (kind, T0)


def test_continuing_motion_wakes_a_few_times_only(pictures, clock):
    for count in range(MAX_WAKES + 1):
        pictures.visit(MOTION, T0 + timedelta(seconds=15 * count))
        assert pictures.worth_a_wake is (count < MAX_WAKES)
        pictures.woken()
        clock.now += 15
    assert pictures.take() == (MOTION, T0 + timedelta(seconds=15 * MAX_WAKES))


def test_motion_after_a_ring_keeps_the_ring(pictures):
    pictures.visit(RING, T0)
    pictures.woken()
    pictures.visit(MOTION, T0 + timedelta(seconds=15))
    assert pictures.take() == (RING, T0)


def test_disabled_wakes_still_accept_a_picture(clock):
    pictures = EventPictures(enabled=False, motion_interval=0)
    pictures.visit(RING, T0)
    assert not pictures.worth_a_wake
    assert pictures.take() == (RING, T0)


@pytest.mark.parametrize("zone", [-9, 0, 2, 5.75])
@pytest.mark.parametrize("seconds", [-1.89, -0.59, 0.7])
def test_upload_is_matched_by_its_name_in_any_zone(pictures, zone, seconds):
    pictures.visit(MOTION, T0)
    named = (T0 + timedelta(hours=zone, seconds=seconds)).replace(tzinfo=None)
    assert pictures.upload(named) == (MOTION, T0)
    assert pictures.is_uploaded(T0)
    assert not pictures.is_wanted


def test_upload_belongs_to_the_event_that_it_names(pictures, clock):
    later = T0 + timedelta(seconds=20)
    pictures.visit(RING, T0)
    pictures.leave_event()
    clock.now += 20
    pictures.visit(MOTION, later)
    assert pictures.upload(T0.replace(tzinfo=None)) == (RING, T0)
    assert pictures.is_wanted and not pictures.is_uploaded(later)
    assert pictures.upload((T0 + timedelta(seconds=9)).replace(tzinfo=None)) is None
    assert pictures.upload(later.replace(tzinfo=None)) == (MOTION, later)


def test_upload_after_the_frame_and_the_session_is_accepted_for_a_minute(pictures, clock):
    pictures.visit(RING, T0)
    assert pictures.take() == (RING, T0)
    pictures.leave_event()
    clock.now += MAX_AGE
    assert pictures.upload(T0.replace(tzinfo=None)) == (RING, T0)
    clock.now += 1
    assert pictures.upload(T0.replace(tzinfo=None)) is None


def test_requested_wake_has_its_own_minute(pictures, clock):
    pictures.visit(RING, T0)
    clock.now += 35
    pictures.woken()
    clock.now += MAX_AGE
    assert pictures.take() == (RING, T0)


def test_late_upload_leaves_the_event_of_the_open_session_wanted(pictures, clock):
    later = T0 + timedelta(seconds=15)
    pictures.visit(RING, T0)
    clock.now += 15
    pictures.visit(MOTION, later)
    pictures.upload(T0.replace(tzinfo=None))
    assert pictures.worth_a_wake
    assert pictures.take() == (MOTION, later)


def test_late_upload_does_not_want_the_event_of_a_closed_session(pictures):
    pictures.visit(RING, T0)
    pictures.woken()
    pictures.visit(MOTION, T0 + timedelta(seconds=15))
    pictures.leave_event()
    pictures.upload(T0.replace(tzinfo=None))
    assert not pictures.is_wanted

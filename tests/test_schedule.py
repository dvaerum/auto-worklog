"""Running something once a day at a fixed time, and not at all if the computer slept through it."""

import threading

import pendulum

from auto_worklog.schedule import DailyTimer

TZ = "Europe/Copenhagen"


class Clock:
    def __init__(self, now):
        self.now = now
        self.waits = []

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now = self.now.add(seconds=seconds)
        return False


def timer(clock, fired, **kwargs):
    return DailyTimer("05:00", lambda: fired.append(clock.now), now=lambda: clock.now, wait=clock.wait, **kwargs)


def test_the_next_run_is_today_if_the_time_is_still_ahead_else_tomorrow():
    t = timer(Clock(pendulum.datetime(2026, 12, 3, 0, 0, tz=TZ)), [])
    assert t.next_due(pendulum.datetime(2026, 12, 3, 4, 59, tz=TZ)) == pendulum.datetime(2026, 12, 3, 5, 0, tz=TZ)
    assert t.next_due(pendulum.datetime(2026, 12, 3, 5, 0, tz=TZ)) == pendulum.datetime(2026, 12, 4, 5, 0, tz=TZ)
    assert t.next_due(pendulum.datetime(2026, 12, 3, 23, 0, tz=TZ)) == pendulum.datetime(2026, 12, 4, 5, 0, tz=TZ)


def test_it_waits_until_the_time_and_then_fires_once():
    fired = []
    clock = Clock(pendulum.datetime(2026, 12, 3, 4, 0, tz=TZ))
    assert timer(clock, fired, poll=600).run_once() is True
    assert len(fired) == 1
    assert pendulum.datetime(2026, 12, 3, 5, 0, tz=TZ) <= fired[0] < pendulum.datetime(2026, 12, 3, 5, 11, tz=TZ)


def test_a_run_the_computer_slept_through_is_skipped():
    fired = []
    clock = Clock(pendulum.datetime(2026, 12, 3, 4, 0, tz=TZ))

    def sleeps_through(seconds):
        clock.now = pendulum.datetime(2026, 12, 3, 9, 0, tz=TZ)  # woke up four hours late
        return False

    t = DailyTimer("05:00", lambda: fired.append(1), now=lambda: clock.now, wait=sleeps_through, grace=1800)
    assert t.run_once() is False
    assert fired == []
    assert t.next_due(clock.now) == pendulum.datetime(2026, 12, 4, 5, 0, tz=TZ)  # and tomorrow's run is still on


def test_a_run_that_is_only_a_little_late_still_fires():
    fired = []
    clock = Clock(pendulum.datetime(2026, 12, 3, 4, 0, tz=TZ))

    def a_bit_late(seconds):
        clock.now = pendulum.datetime(2026, 12, 3, 5, 10, tz=TZ)
        return False

    assert DailyTimer("05:00", lambda: fired.append(1), now=lambda: clock.now, wait=a_bit_late, grace=1800).run_once() is True
    assert fired == [1]


def test_stopping_ends_the_wait_without_firing():
    fired = []
    clock = Clock(pendulum.datetime(2026, 12, 3, 4, 0, tz=TZ))
    t = DailyTimer("05:00", lambda: fired.append(1), now=lambda: clock.now, wait=lambda s: True)
    assert t.run_once() is None
    assert fired == []


def test_a_fire_that_raises_does_not_end_the_timer():
    clock = Clock(pendulum.datetime(2026, 12, 3, 4, 59, tz=TZ))

    def boom():
        raise RuntimeError("hook queue exploded")

    t = DailyTimer("05:00", boom, now=lambda: clock.now, wait=clock.wait, poll=30)
    assert t.run_once() is True  # logged, not raised


# -- a random delay after the set time, so several computers do not all run at the same second -------
def jittered(clock, fired, draw, **kwargs):
    return DailyTimer("05:00", lambda: fired.append(clock.now), now=lambda: clock.now, wait=clock.wait, jitter=1800, draw=draw, **kwargs)


def test_the_run_is_the_set_time_plus_a_random_delay_of_up_to_the_jitter():
    t = jittered(Clock(pendulum.datetime(2026, 12, 3, 0, 0, tz=TZ)), [], draw=lambda: 0.5)
    assert t.next_due(pendulum.datetime(2026, 12, 3, 0, 0, tz=TZ)) == pendulum.datetime(2026, 12, 3, 5, 15, tz=TZ)


def test_the_delay_is_drawn_once_per_day_not_on_every_look():
    draws = iter([0.1, 0.9, 0.9, 0.9])
    t = jittered(Clock(pendulum.datetime(2026, 12, 3, 0, 0, tz=TZ)), [], draw=lambda: next(draws))
    first = t.next_due(pendulum.datetime(2026, 12, 3, 0, 0, tz=TZ))
    assert t.next_due(pendulum.datetime(2026, 12, 3, 1, 0, tz=TZ)) == first == pendulum.datetime(2026, 12, 3, 5, 3, tz=TZ)
    assert t.next_due(pendulum.datetime(2026, 12, 3, 3, 0, tz=TZ)) == first  # still today's draw


def test_each_day_gets_its_own_delay():
    draws = iter([0.0, 1.0])
    t = jittered(Clock(pendulum.datetime(2026, 12, 3, 0, 0, tz=TZ)), [], draw=lambda: next(draws))
    assert t.next_due(pendulum.datetime(2026, 12, 3, 0, 0, tz=TZ)) == pendulum.datetime(2026, 12, 3, 5, 0, tz=TZ)
    assert t.next_due(pendulum.datetime(2026, 12, 3, 6, 0, tz=TZ)) == pendulum.datetime(2026, 12, 4, 5, 30, tz=TZ)


def test_after_todays_delayed_run_the_next_one_is_tomorrow():
    t = jittered(Clock(pendulum.datetime(2026, 12, 3, 0, 0, tz=TZ)), [], draw=lambda: 0.5)
    assert t.next_due(pendulum.datetime(2026, 12, 3, 5, 14, tz=TZ)) == pendulum.datetime(2026, 12, 3, 5, 15, tz=TZ)
    assert t.next_due(pendulum.datetime(2026, 12, 3, 5, 16, tz=TZ)).date() == pendulum.date(2026, 12, 4)


def test_with_the_real_random_source_the_run_always_lands_in_the_window():
    base = pendulum.datetime(2026, 12, 3, 5, 0, tz=TZ)
    for day in range(40):
        t = DailyTimer("05:00", lambda: None, now=lambda: base, wait=lambda s: True, jitter=1800)
        due = t.next_due(base.subtract(hours=1).add(days=day))
        start = base.add(days=day)
        assert start <= due <= start.add(minutes=30)

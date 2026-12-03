"""The unlock / lock decisions, run for real against the in-memory time service.

(The screen lock history is the real ``Day`` class; only the notification pop-ups are captured.)
"""

import pendulum
import pytest

from auto_worklog import logic, services
from auto_worklog.services.memory import MemoryService
from auto_worklog.tracker import Day, ScreenState

TODAY = pendulum.today()
YESTERDAY = TODAY.subtract(days=1)


class Screen:
    """What Tracker() gives: today's lock history and the days before it."""

    def __init__(self, today=(), earlier=()):
        self.today, self.earlier = Day(), Day()
        for when, state in today:
            self.today[when] = state
        for when, state in earlier:
            self.earlier[when] = state

    def from_today_only(self):
        return self.today

    def from_yesterday_and_backwards(self):
        return self.earlier


class Notes:
    """Captures the pop-ups; a test presses a button with ``press``."""

    def __init__(self):
        self.sent = []

    def send_notification(self, **kwargs):
        self.sent.append(kwargs)
        return [len(self.sent)]

    def wait_for_message_ids(self, ids):
        pass

    def press(self, index, action_id):
        self.sent[index]["action_callback_function"](index + 1, action_id)

    def titles(self):
        return [n["title"] for n in self.sent]


@pytest.fixture
def world(monkeypatch):
    service = MemoryService()
    services.set_service(service)
    notes = Notes()
    monkeypatch.setattr(logic, "Notifications", lambda: notes)
    monkeypatch.setattr(logic, "_AUTO_ANSWER", logic.AutoAnswer.disabled)

    def screen(today=(), earlier=()):
        fake = Screen(today, earlier)
        monkeypatch.setattr(logic, "Tracker", lambda *a, **k: fake)
        return fake

    return service, notes, screen


def at(day, hour, minute=0):
    return day.set(hour=hour, minute=minute)


def test_the_first_unlock_of_the_day_offers_to_start_and_yes_starts_five_minutes_early(world):
    service, notes, screen = world
    screen(today=[(at(TODAY, 8), ScreenState.UNLOCKED)])
    logic.first_unlock_today()
    assert notes.titles() == ["First unlock of the day"] and notes.sent[0]["actions"] == ["Yes"]
    notes.press(0, 3)
    started = service.current_entry()
    assert started.description == "Working" and started.start == at(TODAY, 8).subtract(minutes=5)


def test_the_first_unlock_starts_by_itself_when_it_may(world):
    service, notes, screen = world
    screen(today=[(at(TODAY, 8), ScreenState.UNLOCKED)])
    logic.set_auto_answer(logic.AutoAnswer.first_unlock_today)
    logic.first_unlock_today()
    assert service.current_entry() is not None and notes.titles() == ["First unlock of the day (Updated)"]


def test_a_later_unlock_is_not_the_first_one(world):
    service, notes, screen = world
    screen(today=[(at(TODAY, 8), ScreenState.UNLOCKED), (at(TODAY, 9), ScreenState.UNLOCKED)])
    logic.first_unlock_today()
    assert notes.sent == [] and service.current_entry() is None


def test_a_timer_forgotten_over_night_is_stopped_at_the_last_lock_when_it_may(world):
    service, notes, screen = world
    service.start_entry("Working", at(YESTERDAY, 8))
    screen(today=[(at(TODAY, 8), ScreenState.UNLOCKED)], earlier=[(at(YESTERDAY, 17), ScreenState.LOCKED)])
    logic.set_auto_answer(logic.AutoAnswer.forgot_to_stop_yesterday)
    logic.first_unlock_today()
    [forgotten] = [e for e in service.entries_between(YESTERDAY.date(), TODAY.date()) if e.start == at(YESTERDAY, 8)]
    assert forgotten.stop == at(YESTERDAY, 17)
    assert "Forgot to stop Toggl (Updated)" in notes.titles()


def test_a_forgotten_timer_that_was_stopped_by_hand_this_morning_is_corrected_unless_cancelled(world):
    service, notes, screen = world
    service.start_entry("Working", at(YESTERDAY, 8))
    service.stop_current_entry(at(TODAY, 7))            # stopped by hand this morning
    service.start_entry("Working", at(TODAY, 7, 5))     # and a new one is running
    screen(today=[(at(TODAY, 7, 1), ScreenState.UNLOCKED)], earlier=[(at(YESTERDAY, 17), ScreenState.LOCKED)])
    logic.first_unlock_today()
    [asked] = [i for i, n in enumerate(notes.sent) if n["title"].startswith("Manually stopped")]
    assert notes.sent[asked]["actions"] == ["Cancel"]
    notes.press(asked, 1)                               # the pop-up timed out: the correction is made
    [old] = [e for e in service.entries_between(YESTERDAY.date(), TODAY.date()) if e.start == at(YESTERDAY, 8)]
    assert old.stop == at(YESTERDAY, 17)


def test_cancel_leaves_the_entry_as_it_was(world):
    service, notes, screen = world
    service.start_entry("Working", at(YESTERDAY, 8))
    service.stop_current_entry(at(TODAY, 7))
    service.start_entry("Working", at(TODAY, 7, 5))
    screen(today=[(at(TODAY, 7, 1), ScreenState.UNLOCKED)], earlier=[(at(YESTERDAY, 17), ScreenState.LOCKED)])
    logic.first_unlock_today()
    [asked] = [i for i, n in enumerate(notes.sent) if n["title"].startswith("Manually stopped")]
    notes.press(asked, 3)                               # the Cancel button
    [old] = [e for e in service.entries_between(YESTERDAY.date(), TODAY.date()) if e.start == at(YESTERDAY, 8)]
    assert old.stop == at(TODAY, 7)


def test_a_later_unlock_with_nothing_running_offers_to_start_again(world):
    service, notes, screen = world
    service.start_entry("Working", at(TODAY, 8))
    service.stop_current_entry(at(TODAY, 8, 30))
    screen(today=[(at(TODAY, 8), ScreenState.UNLOCKED), (at(TODAY, 9), ScreenState.UNLOCKED)])
    logic.unlock()
    assert notes.titles() == ["Not logging time"]
    notes.press(0, 3)
    assert service.current_entry() is not None


def test_a_later_unlock_with_nothing_logged_today_does_nothing(world):
    service, notes, screen = world
    screen(today=[(at(TODAY, 8), ScreenState.UNLOCKED), (at(TODAY, 9), ScreenState.UNLOCKED)])
    logic.unlock()
    assert notes.sent == []


def test_a_lunch_break_that_was_not_registered_is_registered_when_asked(world):
    service, notes, screen = world
    now = at(TODAY, 12, 30)
    pendulum.travel_to(now, freeze=True)
    try:
        service.start_entry("Working", at(TODAY, 8))
        screen(today=[(at(TODAY, 12, 0), ScreenState.LOCKED), (at(TODAY, 12, 25), ScreenState.UNLOCKED)])
        logic.check_for_lunch_break_when_unlocking()
        assert notes.titles() == ["Lunch break"] and len(notes.sent[0]["actions"]) == 1
        notes.press(0, 3)
        entries = sorted(service.entries_between(TODAY.date(), TODAY.date()), key=lambda e: e.start)
        assert [(e.start, e.stop) for e in entries] == [(at(TODAY, 8), at(TODAY, 12, 0)), (at(TODAY, 12, 25), None)]
    finally:
        pendulum.travel_back()


def test_before_twenty_to_twelve_there_is_no_lunch_break_to_look_for(world):
    service, notes, screen = world
    pendulum.travel_to(at(TODAY, 10), freeze=True)
    try:
        service.start_entry("Working", at(TODAY, 8))
        screen()
        logic.check_for_lunch_break_when_unlocking()
        assert notes.sent == []
    finally:
        pendulum.travel_back()


def test_a_lunch_break_inside_an_entry_that_was_stopped_late_moves_that_entrys_stop(world):
    service, notes, screen = world
    pendulum.travel_to(at(TODAY, 12, 30), freeze=True)
    try:
        service.start_entry("Working", at(TODAY, 8))
        service.stop_current_entry(at(TODAY, 12, 5))        # stopped by hand a little after lunch began
        service.start_entry("Working", at(TODAY, 12, 26))   # and started again
        screen(today=[(at(TODAY, 12, 0), ScreenState.LOCKED), (at(TODAY, 12, 25), ScreenState.UNLOCKED)])
        logic.check_for_lunch_break_when_unlocking()
        assert notes.titles() == ["Lunch break"]
        notes.press(0, 3)
        first = min(service.entries_between(TODAY.date(), TODAY.date()), key=lambda e: e.start)
        assert first.stop == at(TODAY, 12, 0)                # the stop moved back to when the lock began
    finally:
        pendulum.travel_back()

"""What every time-tracking service must do, whatever it talks to.

A backend's test module subclasses ``ServiceContract`` and says how to build one (``make``), and
these tests run against it; a new service (solidtime, Kimai, ...) is done when they pass.
"""

import pendulum

from auto_worklog.services.base import TokenStatus
from auto_worklog.worklog import WorkEntry


def today_at(hour, minute=0):
    return pendulum.today().set(hour=hour, minute=minute)


class ServiceContract:
    def make(self):  # pragma: no cover - implemented by the backend's test class
        raise NotImplementedError

    def test_it_reports_whether_it_can_be_used(self):
        assert isinstance(self.make().check(), TokenStatus)

    def test_a_fresh_service_has_nothing_running_and_nothing_listed(self):
        service = self.make()
        assert service.current_entry() is None
        assert service.entries_between(pendulum.today().date(), pendulum.today().date()) == []

    def test_a_started_entry_is_the_current_one(self):
        service = self.make()
        started = service.start_entry("Working", today_at(8))
        assert started.id and isinstance(started.id, str)
        assert started.description == "Working" and started.stop is None
        assert started.start == today_at(8)
        current = service.current_entry()
        assert current is not None and current.id == started.id and current.stop is None

    def test_starting_without_a_time_starts_now(self):
        service = self.make()
        before = pendulum.now().subtract(seconds=5)
        started = service.start_entry("Working")
        assert before <= started.start <= pendulum.now().add(seconds=5)

    def test_stopping_ends_the_current_entry_and_leaves_nothing_running(self):
        service = self.make()
        started = service.start_entry("Working", today_at(8))
        stopped = service.stop_current_entry(today_at(12))
        assert stopped.id == started.id and stopped.stop == today_at(12) and stopped.start == today_at(8)
        assert service.current_entry() is None

    def test_stopping_without_a_time_stops_now(self):
        service = self.make()
        service.start_entry("Working", pendulum.now().subtract(minutes=10))
        stopped = service.stop_current_entry()
        assert abs((stopped.stop - pendulum.now()).total_seconds()) < 10

    def test_entries_are_listed_for_the_days_asked_for(self):
        service = self.make()
        service.start_entry("Working", today_at(8))
        service.stop_current_entry(today_at(12))
        today = pendulum.today().date()
        [entry] = service.entries_between(today, today)
        assert isinstance(entry, WorkEntry) and entry.description == "Working"
        assert entry.start == today_at(8) and entry.stop == today_at(12)

    def test_a_running_entry_is_listed_with_no_stop(self):
        service = self.make()
        service.start_entry("Working", today_at(8))
        today = pendulum.today().date()
        [entry] = service.entries_between(today, today)
        assert entry.stop is None

    def test_an_entry_that_began_the_evening_before_is_listed_for_the_next_day(self):
        service = self.make()
        service.start_entry("Late", today_at(23).subtract(days=1))
        service.stop_current_entry(today_at(1))
        today = pendulum.today().date()
        assert [e.description for e in service.entries_between(today, today)] == ["Late"]

    def test_entries_of_other_days_are_not_listed(self):
        service = self.make()
        service.start_entry("Old", today_at(8).subtract(days=5))
        service.stop_current_entry(today_at(12).subtract(days=5))
        today = pendulum.today().date()
        assert service.entries_between(today, today) == []
        assert [e.description for e in service.entries_between(today.subtract(days=6), today)] == ["Old"]

    def test_a_stop_time_can_be_corrected_afterwards(self):
        service = self.make()
        service.start_entry("Working", today_at(8))
        stopped = service.stop_current_entry(today_at(12))
        corrected = service.set_stop(stopped, today_at(11, 30))
        assert corrected.id == stopped.id and corrected.stop == today_at(11, 30)
        today = pendulum.today().date()
        [listed] = service.entries_between(today, today)
        assert listed.stop == today_at(11, 30)

    def test_ids_are_unique(self):
        service = self.make()
        first = service.start_entry("a", today_at(8))
        service.stop_current_entry(today_at(9))
        second = service.start_entry("b", today_at(10))
        assert first.id != second.id

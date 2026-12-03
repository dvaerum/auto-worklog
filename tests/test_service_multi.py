"""Several services used as one: reads come from the first, writes go to all."""

import logging

import pendulum
import pytest

from service_contract import ServiceContract, today_at

from auto_worklog.services.base import ServiceUnavailableError
from auto_worklog.services.memory import MemoryService
from auto_worklog.services.multi import MultiService


class TestMultiServiceMeetsTheContract(ServiceContract):
    def make(self):
        return MultiService(MemoryService(), [MemoryService(), MemoryService()])


def pair():
    primary, mirror = MemoryService(), MemoryService()
    return MultiService(primary, [mirror]), primary, mirror


def test_a_started_entry_is_started_in_every_service_at_the_same_time():
    multi, primary, mirror = pair()
    multi.start_entry("Working", today_at(8))
    for service in (primary, mirror):
        current = service.current_entry()
        assert current is not None and current.description == "Working" and current.start == today_at(8)


def test_a_stop_reaches_every_service():
    multi, primary, mirror = pair()
    multi.start_entry("Working", today_at(8))
    multi.stop_current_entry(today_at(12))
    assert primary.current_entry() is None and mirror.current_entry() is None
    today = pendulum.today().date()
    assert [e.stop for e in mirror.entries_between(today, today)] == [today_at(12)]


def test_a_correction_finds_the_matching_entry_in_each_service_though_their_ids_differ():
    multi, primary, mirror = pair()
    mirror.start_entry("something earlier", today_at(6))  # the mirror's ids and entries are its own
    mirror.stop_current_entry(today_at(7))
    started = multi.start_entry("Working", today_at(8))
    multi.stop_current_entry(today_at(12))
    stopped = [e for e in multi.entries_between(pendulum.today().date(), pendulum.today().date()) if e.id == started.id][0]
    multi.set_stop(stopped, today_at(11, 30))
    today = pendulum.today().date()
    working = lambda service: [e for e in service.entries_between(today, today) if e.description == "Working"]
    assert [e.stop for e in working(primary)] == [today_at(11, 30)]
    assert [e.stop for e in working(mirror)] == [today_at(11, 30)]


def test_reads_come_from_the_first_service_only():
    multi, primary, mirror = pair()
    mirror.start_entry("only in the mirror", today_at(9))
    assert multi.current_entry() is None
    assert multi.entries_between(pendulum.today().date(), pendulum.today().date()) == []


class Broken(MemoryService):
    name = "broken"

    def start_entry(self, description, start=None):
        raise ServiceUnavailableError("no dns")

    def stop_current_entry(self, stop=None):
        raise ServiceUnavailableError("no dns")

    def set_stop(self, entry, stop):
        raise ServiceUnavailableError("no dns")

    def entries_between(self, first, last):
        raise ServiceUnavailableError("no dns")


def test_a_mirror_that_fails_is_logged_and_the_others_still_get_the_write(caplog):
    primary, good = MemoryService(), MemoryService()
    multi = MultiService(primary, [Broken(), good])
    with caplog.at_level(logging.WARNING):
        started = multi.start_entry("Working", today_at(8))
        multi.stop_current_entry(today_at(12))
        multi.set_stop(started, today_at(11))
    assert any("broken" in r.getMessage() and "no dns" in r.getMessage() for r in caplog.records)
    today = pendulum.today().date()
    assert [e.stop for e in good.entries_between(today, today)] == [today_at(11)]


def test_the_first_service_failing_is_not_hidden():
    multi = MultiService(Broken(), [MemoryService()])
    with pytest.raises(ServiceUnavailableError):
        multi.start_entry("Working", today_at(8))


def test_the_projects_of_every_service_that_has_any_are_offered():
    class WithCatalog(MemoryService):
        name = "with-catalog"

        def catalogs(self):
            return [(self.name, object())]

    multi = MultiService(MemoryService(), [WithCatalog(), WithCatalog()])
    assert [name for name, _ in multi.catalogs()] == ["with-catalog", "with-catalog"]


def test_one_service_alone_needs_no_fan_out_layer():
    only = MemoryService()
    assert MultiService.of([only]) is only
    assert isinstance(MultiService.of([MemoryService(), MemoryService()]), MultiService)
    with pytest.raises(ValueError):
        MultiService.of([])

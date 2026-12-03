"""The in-memory service meets the contract every service has to meet."""

from service_contract import ServiceContract

from auto_worklog.services.memory import MemoryService


class TestMemoryService(ServiceContract):
    def make(self):
        return MemoryService()


def test_it_has_no_projects_to_keep_in_step():
    assert MemoryService().catalogs() == []

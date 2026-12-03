import pytest

from auto_worklog import services


@pytest.fixture(autouse=True)
def fresh_service():
    """The time service in use is process-wide; give every test its own (offline, in memory)."""
    services.set_service(None)
    yield
    services.set_service(None)

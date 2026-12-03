"""Which services exist, how a config list becomes one service to use, and the process-wide one."""

import pytest

from auto_worklog import services
from auto_worklog.config import ConfigError, parse_config
from auto_worklog.services.memory import MemoryService
from auto_worklog.services.multi import MultiService
from auto_worklog.services.toggl import TogglService


def test_toggl_is_a_known_kind():
    assert "toggl" in services.kinds()


def test_without_any_account_the_service_is_the_in_memory_one():
    assert isinstance(services.build([], default_token=None), MemoryService)


def test_a_token_from_the_command_line_alone_means_toggl_as_before():
    service = services.build([], default_token="tok")
    assert isinstance(service, TogglService) and service.get_token() == "tok"


def test_one_configured_service_is_used_directly():
    service = services.build([{"kind": "toggl"}], default_token="tok")
    assert isinstance(service, TogglService) and service.get_token() == "tok"


def test_several_configured_services_are_used_together_with_the_first_as_primary(monkeypatch):
    class Other(MemoryService):
        name = "other"
        SETTINGS = {"url"}

        @classmethod
        def from_settings(cls, settings, default_token):
            made.append(settings)
            return cls()

    made = []
    monkeypatch.setitem(services.BACKENDS, "other", Other)
    service = services.build([{"kind": "other", "url": "http://x"}, {"kind": "toggl"}], default_token="tok")
    assert isinstance(service, MultiService) and made == [{"url": "http://x"}]
    assert service._primary.name == "other" and [m.name for m in service._mirrors] == ["toggl"]


def test_an_unknown_kind_names_the_ones_there_are():
    with pytest.raises(ValueError, match="toggl"):
        services.build([{"kind": "nope"}], default_token=None)


def test_the_process_wide_service_defaults_to_offline_and_can_be_set():
    assert isinstance(services.get_service(), MemoryService)
    mine = MemoryService()
    services.set_service(mine)
    assert services.get_service() is mine


# -- the config file -----------------------------------------------------------------------------
def test_the_config_takes_a_list_of_services():
    config = parse_config({"services": [{"kind": "toggl", "token_file": "/run/secrets/toggl"}]})
    assert config.services == ({"kind": "toggl", "token_file": "/run/secrets/toggl"},)
    assert parse_config({}).services == ()


@pytest.mark.parametrize("data", [
    {"services": {}},
    {"services": [{}]},
    {"services": [{"kind": "nope"}]},
    {"services": [{"kind": "toggl", "oops": 1}]},
    {"services": ["toggl"]},
])
def test_a_bad_services_list_is_reported_with_where(data):
    with pytest.raises(ConfigError, match="services"):
        parse_config(data)


def test_a_configured_toggl_without_any_token_is_a_setup_error_not_a_crash_later():
    with pytest.raises(ValueError, match="token"):
        services.build([{"kind": "toggl"}], default_token=None)

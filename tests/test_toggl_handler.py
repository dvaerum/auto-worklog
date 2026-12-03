"""Toggl being unreachable must never take the whole process down.

Regression: on 2026-11-11/12 a ConnectionError inside _get_entries_started
called exit(1) without logging anything.  systemd restarted the service every
~20 s for 14 hours (2,334 restarts).
"""

import pendulum
import requests
import pytest
from toggl import api

from auto_worklog import toggl_handler
from auto_worklog.toggl_handler import TogglHandler, TogglUnavailableError, TokenStatus


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def _patch_get(monkeypatch, result):
    def fake_get(*_args, **_kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(toggl_handler.requests, "get", fake_get)


@pytest.mark.parametrize(
    "result, expected",
    [
        (_Response(200), TokenStatus.VALID),
        (_Response(401), TokenStatus.INVALID),
        (_Response(403), TokenStatus.INVALID),
        (_Response(500), TokenStatus.UNREACHABLE),
        (_Response(503), TokenStatus.UNREACHABLE),
        (requests.exceptions.ConnectionError("no dns"), TokenStatus.UNREACHABLE),
        (requests.exceptions.Timeout("slow"), TokenStatus.UNREACHABLE),
    ],
)
def test_check_token_tells_invalid_from_unreachable(monkeypatch, result, expected):
    _patch_get(monkeypatch, result)
    assert TogglHandler(token="t").check_token() is expected


def test_check_token_without_token_is_missing():
    assert TogglHandler().check_token() is TokenStatus.MISSING


def test_validate_token_stays_a_bool(monkeypatch):
    _patch_get(monkeypatch, _Response(200))
    assert TogglHandler(token="t").validate_token() is True
    _patch_get(monkeypatch, _Response(401))
    assert TogglHandler(token="t").validate_token() is False


def test_unreachable_entries_lookup_raises_instead_of_exiting(monkeypatch):
    def boom(*_a, **_k):
        raise requests.exceptions.ConnectionError("no dns")

    monkeypatch.setattr(api.TimeEntry.objects, "filter", boom)

    with pytest.raises(TogglUnavailableError):  # not SystemExit
        TogglHandler(token="t").get_entries_started_today()


def test_unreachable_current_entry_raises_unavailable(monkeypatch):
    def boom(*_a, **_k):
        raise requests.exceptions.ConnectionError("no dns")

    monkeypatch.setattr(api.TimeEntry.objects, "current", boom)

    with pytest.raises(TogglUnavailableError):
        TogglHandler(token="t").get_current_entry()


def test_unreachable_stopped_lookup_raises_unavailable(monkeypatch):
    def boom(*_a, **_k):
        raise requests.exceptions.Timeout("slow")

    monkeypatch.setattr(api.TimeEntry.objects, "filter", boom)

    with pytest.raises(TogglUnavailableError):
        TogglHandler(token="t").get_entries_stopped_today()


def test_unreachable_start_entry_raises_unavailable(monkeypatch):
    def boom(*_a, **_k):
        raise requests.exceptions.ConnectionError("no dns")

    monkeypatch.setattr(api.TimeEntry, "start_and_save", staticmethod(boom))

    with pytest.raises(TogglUnavailableError):
        TogglHandler(token="t").start_entry("work")


def test_retry_sleep_really_sleeps():
    """`from asyncio import sleep` returned an un-awaited coroutine, so the
    5 s pause between retries was a no-op and failures spun in a hot loop."""
    import inspect

    assert not inspect.iscoroutinefunction(toggl_handler.sleep)


# -- entries for the day summary -------------------------------------------------------------
class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_work_entries_are_plain_values_with_project_name_tags_and_description(monkeypatch):
    import pendulum
    from auto_worklog.worklog import WorkEntry

    start = pendulum.datetime(2026, 11, 25, 8, 0, tz="Europe/Copenhagen")
    fakes = [
        _Obj(start=start, stop=start.add(hours=2), description="planning", project_id=7, tags={"b", "a"}),
        _Obj(start=start.add(hours=3), stop=None, description=None, project_id=None, tags=None),
    ]
    seen = {}

    def fake_filter(**conditions):
        seen.update(conditions)
        return fakes

    monkeypatch.setattr(api.TimeEntry.objects, "filter", fake_filter)
    handler = TogglHandler(token="t")
    handler._project_cache = None
    handler._fetch_project_names = lambda: {7: "Alpha"}

    entries = handler.get_work_entries(pendulum.date(2026, 11, 25))

    assert entries == [
        WorkEntry(start=start, stop=start.add(hours=2), description="planning", project="Alpha", tags=("a", "b")),
        WorkEntry(start=start.add(hours=3), stop=None, description="", project=None, tags=()),
    ]
    # the window starts a day early so an entry that began the evening before is seen too
    assert seen["start"] == pendulum.datetime(2026, 11, 24, tz=start.timezone)
    assert seen["stop"] == pendulum.datetime(2026, 11, 26, tz=start.timezone)


class _NoProject:
    """An entry without a project, as toggl-cli really has it: reading `.project` raises
    AttributeError ("has not set mapping field") instead of giving None."""

    def __init__(self, **kw):
        self.__dict__.update(kw)

    @property
    def project(self):
        raise AttributeError("Instance Working (#1) has not set mapping field 'project'/'project_id'")


def test_an_entry_without_a_project_is_read_as_having_none(monkeypatch):
    import pendulum
    from auto_worklog.worklog import WorkEntry

    start = pendulum.datetime(2026, 11, 25, 8, 0, tz="Europe/Copenhagen")
    fake = _NoProject(start=start, stop=start.add(hours=1), description="Working", tags=None)
    monkeypatch.setattr(api.TimeEntry.objects, "filter", lambda **_: [fake])

    entries = TogglHandler(token="t").get_work_entries(pendulum.date(2026, 11, 25))

    assert entries == [WorkEntry(start=start, stop=start.add(hours=1), description="Working", project=None, tags=())]


def test_work_entries_in_offline_mode_are_none_not_an_empty_day():
    import pendulum

    assert TogglHandler().get_work_entries(pendulum.date(2026, 11, 25)) is None


def test_work_entries_while_unreachable_raise_unavailable(monkeypatch):
    import pendulum

    def boom(**_):
        raise requests.exceptions.ConnectionError("no dns")

    monkeypatch.setattr(api.TimeEntry.objects, "filter", boom)
    with pytest.raises(TogglUnavailableError):
        TogglHandler(token="t").get_work_entries(pendulum.date(2026, 11, 25))


# -- when Toggl refuses, the log must say which request it was ----------------------------------
class _ProjectEntry:
    """An entry that names its project by id, as toggl-cli stores it. Reading `.project` would be a
    request of its own (GET /projects/<id>), which Toggl answered with 402 "Premium"; it must not happen."""

    start = pendulum.datetime(2026, 11, 25, 8, 0, tz="Europe/Copenhagen")
    stop = start.add(hours=1)
    description = "Working"
    tags = None

    def __init__(self, project_id):
        self.__dict__["project_id"] = project_id

    @property
    def project(self):
        raise AssertionError("the project must come from the project list, not from a request per entry")


def handler_with_projects(monkeypatch, entries, names, fetches=None):
    monkeypatch.setattr(api.TimeEntry.objects, "filter", lambda **_: entries)
    handler = TogglHandler(token="t")
    handler._project_cache = None

    def fetch():
        if fetches is not None:
            fetches.append(1)
        if isinstance(names, Exception):
            raise names
        return names

    handler._fetch_project_names = fetch
    return handler


def test_a_refused_entry_list_names_the_day_and_that_it_was_the_list(monkeypatch):
    def refuse(**_):
        raise RuntimeError("Request tried to utilized Premium functionality on workspace which is not Premium!")

    monkeypatch.setattr(api.TimeEntry.objects, "filter", refuse)
    with pytest.raises(toggl_handler.TogglLookupError) as caught:
        TogglHandler(token="t").get_work_entries(pendulum.date(2026, 11, 25))
    message = str(caught.value)
    assert "listing the time entries" in message and "2026-11-25" in message and "Premium" in message
    assert isinstance(caught.value.__cause__, RuntimeError)  # the original error stays attached for the traceback


def test_the_project_name_comes_from_the_project_list_not_from_a_request_per_entry(monkeypatch):
    handler = handler_with_projects(monkeypatch, [_ProjectEntry(7)], {7: "10 (Alpha)"})
    [entry] = handler.get_work_entries(pendulum.date(2026, 11, 25))
    assert entry.project == "10 (Alpha)"


def test_the_project_list_is_fetched_once_and_reused(monkeypatch):
    fetches = []
    handler = handler_with_projects(monkeypatch, [_ProjectEntry(7), _ProjectEntry(7)], {7: "10 (Alpha)"}, fetches)
    handler.get_work_entries(pendulum.date(2026, 11, 25))
    handler.get_work_entries(pendulum.date(2026, 11, 24))
    assert len(fetches) == 1


def test_an_unknown_project_refreshes_the_list_once_and_then_reads_as_none(monkeypatch):
    fetches = []
    handler = handler_with_projects(monkeypatch, [_ProjectEntry(99), _ProjectEntry(99)], {7: "10 (Alpha)"}, fetches)
    entries = handler.get_work_entries(pendulum.date(2026, 11, 25))
    assert [e.project for e in entries] == [None, None]
    assert len(fetches) == 2  # the first fill, and one refresh for the id that was not in it (not one per entry)


def test_an_entry_without_a_project_never_needs_the_list(monkeypatch):
    fetches = []
    handler = handler_with_projects(monkeypatch, [_NoProject(start=_ProjectEntry.start, stop=_ProjectEntry.stop, description="Working", tags=None)], {}, fetches)
    [entry] = handler.get_work_entries(pendulum.date(2026, 11, 25))
    assert entry.project is None and fetches == []


def test_a_refused_project_list_names_that_it_was_the_project_list(monkeypatch):
    refused = RuntimeError("Request tried to utilized Premium functionality on workspace which is not Premium!")
    handler = handler_with_projects(monkeypatch, [_ProjectEntry(7)], refused)
    with pytest.raises(toggl_handler.TogglLookupError) as caught:
        handler.get_work_entries(pendulum.date(2026, 11, 25))
    assert "listing the Toggl projects" in str(caught.value) and "Premium" in str(caught.value)


def test_a_network_failure_is_still_toggl_unavailable_not_a_lookup_error(monkeypatch):
    def down(**_):
        raise requests.exceptions.ConnectionError("no route")

    monkeypatch.setattr(api.TimeEntry.objects, "filter", down)
    with pytest.raises(TogglUnavailableError):
        TogglHandler(token="t").get_work_entries(pendulum.date(2026, 11, 25))


def test_the_real_toggl_cli_keeps_an_entrys_project_id_where_the_handler_reads_it():
    """The handler reads `entry.__dict__["project_id"]` instead of `.project` (a request per entry);
    this pins that spot against the real library, which the fakes above cannot."""
    from toggl import utils

    config = utils.Config.factory(None)
    config.api_token = "x"
    common = dict(config=config, workspace_id=5, start="2026-11-25T08:00:00+00:00", stop="2026-11-25T09:00:00+00:00",
                  description="Working", tags=[], duration=3600)
    with_project = api.TimeEntry.deserialize(id=1, project_id=7, **common)
    without = api.TimeEntry.deserialize(id=2, project_id=None, **common)
    assert with_project.__dict__.get("project_id") == 7
    assert without.__dict__.get("project_id") is None

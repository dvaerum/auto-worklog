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
TZ = "Europe/Copenhagen"


class FakeApi:
    """Toggl's REST API for one workspace: the entries of `entries`, the projects of `projects`."""

    def __init__(self, entries=None, projects=None):
        self.entries, self.projects, self.calls = entries or [], projects or [], []

    def request(self, method, path, body=None, params=None):
        self.calls.append((method, path, params))
        if isinstance(self.entries, Exception) and path == "/me/time_entries":
            raise self.entries
        if isinstance(self.projects, Exception) and "/projects" in path:
            raise self.projects
        if path == "/me":
            return {"default_workspace_id": 7}
        if path == "/me/time_entries":
            return self.entries
        if path.startswith("/workspaces/7/projects"):
            return self.projects
        raise AssertionError(path)

    def count(self, path_part):
        return sum(1 for _, path, _ in self.calls if path_part in path)


def handler_for(api_fake):
    handler = TogglHandler(token="t")
    handler._project_cache = None
    handler._api = lambda: api_fake
    return handler


def entry_json(**kw):
    base = {"id": 1, "start": "2026-11-25T07:00:00+00:00", "stop": "2026-11-25T09:00:00+00:00",
            "description": "planning", "project_id": None, "tags": []}
    return {**base, **kw}


def test_work_entries_are_plain_values_with_project_name_tags_and_description():
    fake = FakeApi(
        [entry_json(project_id=7, tags=["b", "a"]), entry_json(id=2, start="2026-11-25T11:00:00+00:00", stop=None, description=None)],
        [{"id": 7, "name": "Alpha", "active": True}],
    )
    entries = handler_for(fake).get_work_entries(pendulum.date(2026, 11, 25))
    assert entries[0].project == "Alpha" and entries[0].tags == ("a", "b") and entries[0].description == "planning"
    assert entries[0].start == pendulum.datetime(2026, 11, 25, 8, tz=TZ) and entries[0].stop == pendulum.datetime(2026, 11, 25, 10, tz=TZ)
    assert entries[1].project is None and entries[1].stop is None and entries[1].description == ""  # a running entry


def test_a_whole_range_of_days_is_one_request_for_the_entries():
    fake = FakeApi([entry_json()], [])
    handler_for(fake).get_work_entries_between(pendulum.date(2026, 11, 16), pendulum.date(2026, 11, 25))
    assert fake.count("/me/time_entries") == 1
    [(_, _, params)] = [c for c in fake.calls if c[1] == "/me/time_entries"]
    # a day early, like before: an entry that began the evening before may run into the first day
    assert pendulum.parse(params["start_date"]) == pendulum.datetime(2026, 11, 15, tz=TZ)
    assert pendulum.parse(params["end_date"]) == pendulum.datetime(2026, 11, 26, tz=TZ)


def test_one_day_asks_for_the_day_before_up_to_the_end_of_the_day():
    fake = FakeApi([], [])
    handler_for(fake).get_work_entries(pendulum.date(2026, 11, 25))
    [(_, _, params)] = [c for c in fake.calls if c[1] == "/me/time_entries"]
    assert pendulum.parse(params["start_date"]) == pendulum.datetime(2026, 11, 24, tz=TZ)
    assert pendulum.parse(params["end_date"]) == pendulum.datetime(2026, 11, 26, tz=TZ)


def test_the_project_list_is_fetched_once_and_reused():
    fake = FakeApi([entry_json(project_id=7)], [{"id": 7, "name": "Alpha", "active": True}])
    handler = handler_for(fake)
    handler.get_work_entries(pendulum.date(2026, 11, 25))
    handler.get_work_entries(pendulum.date(2026, 11, 24))
    assert fake.count("/projects") == 1


def test_an_unknown_project_refreshes_the_list_once_and_then_reads_as_none():
    fake = FakeApi([entry_json(project_id=99), entry_json(id=2, project_id=99)], [{"id": 7, "name": "Alpha", "active": True}])
    entries = handler_for(fake).get_work_entries(pendulum.date(2026, 11, 25))
    assert [e.project for e in entries] == [None, None]
    assert fake.count("/projects") == 2  # the first fill, and one refresh for an id that was not in it (not one per entry)


def test_an_entry_without_a_project_never_needs_the_list():
    fake = FakeApi([entry_json(project_id=None)], [])
    [entry] = handler_for(fake).get_work_entries(pendulum.date(2026, 11, 25))
    assert entry.project is None and fake.count("/projects") == 0


def test_a_refused_entry_list_names_the_range_and_that_it_was_the_list():
    fake = FakeApi(RuntimeError("boom from toggl"), [])
    with pytest.raises(toggl_handler.TogglLookupError) as caught:
        handler_for(fake).get_work_entries_between(pendulum.date(2026, 11, 16), pendulum.date(2026, 11, 25))
    assert "listing the time entries" in str(caught.value) and "2026-11-16" in str(caught.value) and "boom from toggl" in str(caught.value)


def test_a_refused_project_list_names_that_it_was_the_project_list():
    fake = FakeApi([entry_json(project_id=7)], RuntimeError("boom from toggl"))
    with pytest.raises(toggl_handler.TogglLookupError) as caught:
        handler_for(fake).get_work_entries(pendulum.date(2026, 11, 25))
    assert "listing the Toggl projects" in str(caught.value)


def test_the_hourly_limit_passes_through_as_itself_not_as_a_lookup_error():
    from auto_worklog.toggl_rest import TogglQuotaError

    for broken in (FakeApi(TogglQuotaError(900), []), FakeApi([entry_json(project_id=7)], TogglQuotaError(900))):
        with pytest.raises(TogglQuotaError):
            handler_for(broken).get_work_entries(pendulum.date(2026, 11, 25))


def test_work_entries_in_offline_mode_are_none_not_an_empty_day():
    import pendulum

    assert TogglHandler().get_work_entries(pendulum.date(2026, 11, 25)) is None


def test_work_entries_while_unreachable_raise_unavailable():
    fake = FakeApi(requests.exceptions.ConnectionError("no dns"), [])
    with pytest.raises(TogglUnavailableError):
        handler_for(fake).get_work_entries(pendulum.date(2026, 11, 25))

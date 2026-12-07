"""Toggl being unreachable must never take the whole process down, and toggl-cli's objects stay inside.

Regression: on 2026-11-11/12 a ConnectionError inside the entry lookup called exit(1) without
logging anything. systemd restarted the service every ~20 s for 14 hours (2,334 restarts).
"""

import pendulum
import requests
import pytest
from toggl import api

from auto_worklog.services import toggl as toggl_service
from auto_worklog.services.base import ServiceLookupError, ServiceUnavailableError, TokenStatus
from auto_worklog.services.toggl import TogglService
from auto_worklog.worklog import WorkEntry


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def _patch_get(monkeypatch, result):
    def fake_get(*_args, **_kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(toggl_service.requests, "get", fake_get)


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
def test_check_tells_invalid_from_unreachable(monkeypatch, result, expected):
    _patch_get(monkeypatch, result)
    assert TogglService("t").check() is expected


def test_check_without_a_token_is_missing():
    assert TogglService(None).check() is TokenStatus.MISSING


def _boom(error):
    def raiser(*_a, **_k):
        raise error

    return raiser


def test_unreachable_current_entry_raises_unavailable(monkeypatch):
    monkeypatch.setattr(api.TimeEntry.objects, "current", _boom(requests.exceptions.ConnectionError("no dns")))
    with pytest.raises(ServiceUnavailableError):  # not SystemExit
        TogglService("t").current_entry()


def test_unreachable_start_entry_raises_unavailable(monkeypatch):
    monkeypatch.setattr(api.TimeEntry, "start_and_save", staticmethod(_boom(requests.exceptions.ConnectionError("no dns"))))
    with pytest.raises(ServiceUnavailableError):
        TogglService("t").start_entry("work")


def test_unreachable_stop_raises_unavailable(monkeypatch):
    monkeypatch.setattr(api.TimeEntry.objects, "current", _boom(requests.exceptions.Timeout("slow")))
    with pytest.raises(ServiceUnavailableError):
        TogglService("t").stop_current_entry()


def test_unreachable_correction_raises_unavailable(monkeypatch):
    monkeypatch.setattr(api.TimeEntry.objects, "get", _boom(requests.exceptions.ConnectionError("no dns")))
    with pytest.raises(ServiceUnavailableError):
        TogglService("t").set_stop(WorkEntry(start=pendulum.now(), stop=None, id="5"), pendulum.now())


def test_retry_sleep_really_sleeps():
    """`from asyncio import sleep` returned an un-awaited coroutine, so the
    5 s pause between retries was a no-op and failures spun in a hot loop."""
    import inspect

    assert not inspect.iscoroutinefunction(toggl_service.sleep)


# -- toggl-cli's objects come out as plain entries --------------------------------------------------
class _Raw:
    """What toggl-cli gives for an entry."""

    def __init__(self, id=7, start=None, stop=None, description="Working"):
        self.id, self.start, self.stop, self.description = id, start or pendulum.datetime(2026, 11, 25, 8), stop, description
        self.saved = False
        self.stopped_at = None

    def stop_and_save(self, stop):
        self.stop, self.stopped_at = stop, stop

    def save(self):
        self.saved = True


def test_the_running_entry_comes_out_as_a_plain_entry(monkeypatch):
    monkeypatch.setattr(api.TimeEntry.objects, "current", lambda: _Raw(id=7))
    entry = TogglService("t").current_entry()
    assert entry == WorkEntry(start=pendulum.datetime(2026, 11, 25, 8), stop=None, description="Working", id="7")


class _RunningRaw:
    """toggl-cli leaves `stop` unset (not None) while the timer runs."""

    id = 8
    start = pendulum.datetime(2026, 11, 25, 8)
    description = "Working"

    def __getattr__(self, name):
        if name == "stop":
            raise AttributeError("Instance of TimeEntry has not set 'stop'")
        raise AttributeError(name)


def test_a_running_entry_without_a_stop_attribute_is_read_as_none(monkeypatch):
    monkeypatch.setattr(api.TimeEntry.objects, "current", lambda: _RunningRaw())
    assert TogglService("t").current_entry().stop is None


def test_no_running_entry_is_none(monkeypatch):
    monkeypatch.setattr(api.TimeEntry.objects, "current", lambda: None)
    assert TogglService("t").current_entry() is None


def test_stopping_stops_the_running_entry_and_returns_it_plain(monkeypatch):
    raw = _Raw()
    monkeypatch.setattr(api.TimeEntry.objects, "current", lambda: raw)
    stopped = TogglService("t").stop_current_entry(pendulum.datetime(2026, 11, 25, 12))
    assert raw.stopped_at == pendulum.datetime(2026, 11, 25, 12) and stopped.stop == pendulum.datetime(2026, 11, 25, 12)


def test_stopping_when_nothing_runs_is_an_error_not_a_crash(monkeypatch):
    monkeypatch.setattr(api.TimeEntry.objects, "current", lambda: None)
    with pytest.raises(LookupError):
        TogglService("t").stop_current_entry()


def test_a_stop_before_the_start_is_not_sent_to_toggl(monkeypatch):
    raw = _Raw(start=pendulum.datetime(2026, 11, 25, 8))
    monkeypatch.setattr(api.TimeEntry.objects, "current", lambda: raw)
    sent = []

    class Notifications:
        def send_notification(self, **kwargs):
            sent.append(kwargs["title"])

    monkeypatch.setattr(toggl_service, "Notifications", Notifications)
    TogglService("t").stop_current_entry(pendulum.datetime(2026, 11, 25, 7))
    assert raw.stopped_at is None and sent == ["Error: Stop time < Start time"]


def test_a_correction_changes_the_stop_of_the_entry_with_that_id(monkeypatch):
    raw = _Raw(id=9, stop=pendulum.datetime(2026, 11, 25, 12))
    asked = []
    monkeypatch.setattr(api.TimeEntry.objects, "get", lambda id: asked.append(id) or raw)
    changed = TogglService("t").set_stop(WorkEntry(start=raw.start, stop=raw.stop, id="9"), pendulum.datetime(2026, 11, 25, 11))
    assert asked == [9] and raw.stop == pendulum.datetime(2026, 11, 25, 11) and raw.saved
    assert changed.stop == pendulum.datetime(2026, 11, 25, 11)


def test_the_projects_can_be_kept_in_step_only_with_a_token():
    assert TogglService(None).catalogs() == []
    [(name, catalog)] = TogglService("t").catalogs()
    assert name == "toggl" and hasattr(catalog, "existing")


def test_the_token_can_come_from_a_file_named_in_the_settings(tmp_path):
    token = tmp_path / "token"
    token.write_text("abc123\n")
    assert TogglService.from_settings({"token_file": str(token)}, default_token="cli").get_token() == "abc123"
    assert TogglService.from_settings({}, default_token="cli").get_token() == "cli"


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
    handler = TogglService("t")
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
    entries = handler_for(fake).entries_between(pendulum.date(2026, 11, 25), pendulum.date(2026, 11, 25))
    assert entries[0].project == "Alpha" and entries[0].tags == ("a", "b") and entries[0].description == "planning"
    assert entries[0].start == pendulum.datetime(2026, 11, 25, 8, tz=TZ) and entries[0].stop == pendulum.datetime(2026, 11, 25, 10, tz=TZ)
    assert entries[1].project is None and entries[1].stop is None and entries[1].description == ""  # a running entry


def test_a_whole_range_of_days_is_one_request_for_the_entries():
    fake = FakeApi([entry_json()], [])
    handler_for(fake).entries_between(pendulum.date(2026, 11, 16), pendulum.date(2026, 11, 25))
    assert fake.count("/me/time_entries") == 1
    [(_, _, params)] = [c for c in fake.calls if c[1] == "/me/time_entries"]
    # a day early, like before: an entry that began the evening before may run into the first day
    assert pendulum.parse(params["start_date"]) == pendulum.datetime(2026, 11, 15, tz=TZ)
    assert pendulum.parse(params["end_date"]) == pendulum.datetime(2026, 11, 26, tz=TZ)


def test_one_day_asks_for_the_day_before_up_to_the_end_of_the_day():
    fake = FakeApi([], [])
    handler_for(fake).entries_between(pendulum.date(2026, 11, 25), pendulum.date(2026, 11, 25))
    [(_, _, params)] = [c for c in fake.calls if c[1] == "/me/time_entries"]
    assert pendulum.parse(params["start_date"]) == pendulum.datetime(2026, 11, 24, tz=TZ)
    assert pendulum.parse(params["end_date"]) == pendulum.datetime(2026, 11, 26, tz=TZ)


def test_the_project_list_is_fetched_once_and_reused():
    fake = FakeApi([entry_json(project_id=7)], [{"id": 7, "name": "Alpha", "active": True}])
    handler = handler_for(fake)
    handler.entries_between(pendulum.date(2026, 11, 25), pendulum.date(2026, 11, 25))
    handler.entries_between(pendulum.date(2026, 11, 24), pendulum.date(2026, 11, 24))
    assert fake.count("/projects") == 1


def test_an_unknown_project_refreshes_the_list_once_and_then_reads_as_none():
    fake = FakeApi([entry_json(project_id=99), entry_json(id=2, project_id=99)], [{"id": 7, "name": "Alpha", "active": True}])
    entries = handler_for(fake).entries_between(pendulum.date(2026, 11, 25), pendulum.date(2026, 11, 25))
    assert [e.project for e in entries] == [None, None]
    assert fake.count("/projects") == 2  # the first fill, and one refresh for an id that was not in it (not one per entry)


def test_an_entry_without_a_project_never_needs_the_list():
    fake = FakeApi([entry_json(project_id=None)], [])
    [entry] = handler_for(fake).entries_between(pendulum.date(2026, 11, 25), pendulum.date(2026, 11, 25))
    assert entry.project is None and fake.count("/projects") == 0


def test_a_refused_entry_list_names_the_range_and_that_it_was_the_list():
    fake = FakeApi(RuntimeError("boom from toggl"), [])
    with pytest.raises(ServiceLookupError) as caught:
        handler_for(fake).entries_between(pendulum.date(2026, 11, 16), pendulum.date(2026, 11, 25))
    assert "listing the time entries" in str(caught.value) and "2026-11-16" in str(caught.value) and "boom from toggl" in str(caught.value)


def test_a_refused_project_list_names_that_it_was_the_project_list():
    fake = FakeApi([entry_json(project_id=7)], RuntimeError("boom from toggl"))
    with pytest.raises(ServiceLookupError) as caught:
        handler_for(fake).entries_between(pendulum.date(2026, 11, 25), pendulum.date(2026, 11, 25))
    assert "listing the Toggl projects" in str(caught.value)


def test_the_hourly_limit_passes_through_as_itself_not_as_a_lookup_error():
    from auto_worklog.toggl_rest import TogglQuotaError

    for broken in (FakeApi(TogglQuotaError(900), []), FakeApi([entry_json(project_id=7)], TogglQuotaError(900))):
        with pytest.raises(TogglQuotaError):
            handler_for(broken).entries_between(pendulum.date(2026, 11, 25), pendulum.date(2026, 11, 25))


def test_a_rate_limit_passes_through_as_itself_not_as_a_lookup_error():
    from auto_worklog.toggl_rest import RateLimitError

    for broken in (FakeApi(RateLimitError(30), []), FakeApi([entry_json(project_id=7)], RateLimitError(30))):
        with pytest.raises(RateLimitError):
            handler_for(broken).entries_between(pendulum.date(2026, 11, 25), pendulum.date(2026, 11, 25))


def test_work_entries_while_unreachable_raise_unavailable():
    fake = FakeApi(requests.exceptions.ConnectionError("no dns"), [])
    with pytest.raises(ServiceUnavailableError):
        handler_for(fake).entries_between(pendulum.date(2026, 11, 25), pendulum.date(2026, 11, 25))


# -- the timer calls give up after a few tries and name a 402 for what it is ----------------------
from toggl import exceptions as toggl_exceptions  # noqa: E402


def _server_error():
    return toggl_exceptions.TogglServerException(500, "boom")


def test_starting_gives_up_after_a_few_server_errors_instead_of_retrying_forever(monkeypatch):
    calls, pauses = [], []

    def failing(**_kwargs):
        calls.append(1)
        raise _server_error()

    monkeypatch.setattr(api.TimeEntry, "start_and_save", staticmethod(failing))
    monkeypatch.setattr(toggl_service, "sleep", pauses.append)
    with pytest.raises(ServiceUnavailableError, match="server errors"):
        TogglService("t").start_entry("work")
    assert len(calls) == 5 and pauses == [5] * 4  # five tries, a pause between them


def test_starting_that_works_on_a_later_try_returns_the_entry(monkeypatch):
    attempts = []

    def flaky(**_kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise _server_error()
        return _Raw(id=11)

    monkeypatch.setattr(api.TimeEntry, "start_and_save", staticmethod(flaky))
    monkeypatch.setattr(toggl_service, "sleep", lambda seconds: None)
    assert TogglService("t").start_entry("work").id == "11"


def test_stopping_gives_up_after_a_few_server_errors_too(monkeypatch):
    class Failing(_Raw):
        def stop_and_save(self, stop):
            raise _server_error()

    monkeypatch.setattr(api.TimeEntry.objects, "current", lambda: Failing())
    monkeypatch.setattr(toggl_service, "sleep", lambda seconds: None)
    with pytest.raises(ServiceUnavailableError, match="server errors"):
        TogglService("t").stop_current_entry(pendulum.datetime(2026, 11, 25, 12))


def test_a_402_from_the_timer_calls_is_a_plan_refusal_because_the_headers_are_not_visible(monkeypatch):
    from auto_worklog.toggl_rest import PlanRefusalError

    def refused(**_kwargs):
        raise toggl_exceptions.TogglPremiumException("Request tried to utilized Premium functionality on workspace which is not Premium!")

    monkeypatch.setattr(api.TimeEntry, "start_and_save", staticmethod(refused))
    with pytest.raises(PlanRefusalError) as caught:
        TogglService("t").start_entry("work")
    assert "402" in str(caught.value)


def test_projects_asked_for_at_the_same_time_are_listed_once():
    """The two weeks sent at start-up each look up project names; both used to list the projects."""
    import threading
    import time

    handler = TogglService("t")
    listed = []

    def slow_list():
        listed.append(1)
        time.sleep(0.2)
        return {7: "Alpha"}

    handler._fetch_project_names = slow_list
    found = []
    threads = [threading.Thread(target=lambda: found.append(handler._project_names())) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(listed) == 1 and found == [{7: "Alpha"}] * 3


def _premium():
    return toggl_exceptions.TogglPremiumException("Request tried to utilized Premium functionality on workspace which is not Premium!")


def test_a_402_when_reading_the_running_entry_is_a_plan_refusal_not_a_raw_exception(monkeypatch):
    from auto_worklog.toggl_rest import PlanRefusalError

    def refused():
        raise _premium()

    monkeypatch.setattr(api.TimeEntry.objects, "current", refused)
    with pytest.raises(PlanRefusalError):
        handler_for(FakeApi([], [])).current_entry()


def test_a_402_when_stopping_is_a_plan_refusal_even_while_looking_up_the_running_entry(monkeypatch):
    from auto_worklog.toggl_rest import PlanRefusalError

    def refused():
        raise _premium()

    monkeypatch.setattr(api.TimeEntry.objects, "current", refused)
    with pytest.raises(PlanRefusalError):
        handler_for(FakeApi([], [])).stop_current_entry()


def test_a_402_when_setting_a_stop_is_a_plan_refusal(monkeypatch):
    from auto_worklog.toggl_rest import PlanRefusalError

    def refused(_id):
        raise _premium()

    monkeypatch.setattr(api.TimeEntry.objects, "get", refused)
    with pytest.raises(PlanRefusalError):
        handler_for(FakeApi([], [])).set_stop(WorkEntry(start=pendulum.now(), stop=None, id="5"), pendulum.now())


def test_a_402_when_saving_a_stop_is_a_plan_refusal_too(monkeypatch):
    from auto_worklog.toggl_rest import PlanRefusalError

    class Raw:
        id = 5
        start = pendulum.now()

        def save(self):
            raise _premium()

    monkeypatch.setattr(api.TimeEntry.objects, "get", lambda _id: Raw())
    with pytest.raises(PlanRefusalError):
        handler_for(FakeApi([], [])).set_stop(WorkEntry(start=pendulum.now(), stop=None, id="5"), pendulum.now())


def test_a_timer_402_that_is_the_hourly_limit_is_reported_as_the_limit(monkeypatch):
    """toggl-cli hides the quota headers, so the timer's 402 is checked with one REST call: its reply
    carries the reset time when the limit is what refused it."""
    from auto_worklog.toggl_rest import TogglQuotaError

    def refused(**_kwargs):
        raise _premium()

    monkeypatch.setattr(api.TimeEntry, "start_and_save", staticmethod(refused))
    handler = handler_for(FakeApi(TogglQuotaError(618), []))
    with pytest.raises(TogglQuotaError) as caught:
        handler.start_entry("work")
    assert caught.value.resets_in == 618


def test_a_timer_402_that_the_rest_call_does_not_confirm_as_the_limit_stays_a_plan_refusal(monkeypatch):
    from auto_worklog.toggl_rest import PlanRefusalError

    def refused(**_kwargs):
        raise _premium()

    monkeypatch.setattr(api.TimeEntry, "start_and_save", staticmethod(refused))
    with pytest.raises(PlanRefusalError):
        handler_for(FakeApi([], [])).start_entry("work")

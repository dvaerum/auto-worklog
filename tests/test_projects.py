"""Keeping the Toggl projects in step with a list another tool provides."""

import json
import sys

import pytest

from auto_worklog.config import ConfigError, parse_config
from auto_worklog.projects import (
    ProjectSource,
    TogglProjects,
    plan_sync,
    project_names,
    sync_projects,
)
from auto_worklog.worklog import MappingConfig, WorkEntry

import pendulum

LIST = [{"id": 1, "code": "10", "name": "Alpha"}, {"id": 2, "code": "20", "name": "Beta"}]


def test_the_list_becomes_toggl_project_names():
    assert project_names(LIST) == ["10 (Alpha)", "20 (Beta)"]


@pytest.mark.parametrize("bad", [{}, [1], [{"code": "1"}], [{"code": "", "name": "x"}], [{"code": "1", "name": 2}]])
def test_a_malformed_list_is_rejected(bad):
    with pytest.raises(ValueError):
        project_names(bad)


def test_the_plan_creates_missing_archives_extra_and_revives_archived():
    existing = {"10 (Alpha)": True, "30 (Old)": True, "20 (Beta)": False}  # name -> active
    plan = plan_sync(existing, ["10 (Alpha)", "20 (Beta)", "40 (New)"])
    assert plan.create == ["40 (New)"]
    assert plan.archive == ["30 (Old)"]
    assert plan.unarchive == ["20 (Beta)"]


def test_an_empty_wanted_list_archives_nothing():
    # a failing source that printed "[]" must not wipe the user's Toggl projects
    plan = plan_sync({"10 (Alpha)": True}, [])
    assert not (plan.create or plan.archive or plan.unarchive)


def test_matching_ignores_case_and_surrounding_space():
    plan = plan_sync({" 10 (alpha) ": True}, ["10 (Alpha)"])
    assert not (plan.create or plan.archive or plan.unarchive)


def test_the_source_command_is_run_and_its_json_read(tmp_path):
    code = f"import json;print(json.dumps({LIST!r}))"
    assert ProjectSource([sys.executable, "-c", code], timeout=10).names() == ["10 (Alpha)", "20 (Beta)"]


def test_a_failing_or_garbled_source_raises():
    with pytest.raises(RuntimeError, match="exit code 3"):
        ProjectSource([sys.executable, "-c", "import sys; sys.exit(3)"], timeout=10).names()
    with pytest.raises(RuntimeError, match="JSON"):
        ProjectSource([sys.executable, "-c", "print('nope')"], timeout=10).names()


class FakeToggl:
    """Stands in for the Toggl REST API: workspace 7 with some projects."""

    def __init__(self, projects):
        self.projects = {p["id"]: dict(p) for p in projects}
        self.calls = []
        self.next_id = 100

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/me":
            return {"default_workspace_id": 7}
        assert path.startswith("/workspaces/7/projects"), path
        if method == "GET":
            return list(self.projects.values())
        if method == "POST":
            self.next_id += 1
            self.projects[self.next_id] = {"id": self.next_id, "name": body["name"], "active": True}
            return self.projects[self.next_id]
        if method == "PUT":
            pid = int(path.rsplit("/", 1)[1])
            self.projects[pid].update(body)
            return self.projects[pid]
        raise AssertionError(method)


def test_sync_applies_the_plan_through_the_api():
    api = FakeToggl([
        {"id": 1, "name": "10 (Alpha)", "active": True},
        {"id": 2, "name": "30 (Old)", "active": True},
        {"id": 3, "name": "20 (Beta)", "active": False},
    ])

    result = sync_projects(TogglProjects(api.request), ["10 (Alpha)", "20 (Beta)", "40 (New)"])

    assert (result.created, result.archived, result.unarchived) == (["40 (New)"], ["30 (Old)"], ["20 (Beta)"])
    state = {p["name"]: p["active"] for p in api.projects.values()}
    assert state == {"10 (Alpha)": True, "30 (Old)": False, "20 (Beta)": True, "40 (New)": True}
    assert not any(method == "DELETE" for method, *_ in api.calls)  # archive, never delete


def test_a_second_sync_changes_nothing():
    api = FakeToggl([{"id": 1, "name": "10 (Alpha)", "active": True}])
    sync_projects(TogglProjects(api.request), ["10 (Alpha)", "20 (Beta)"])
    again = sync_projects(TogglProjects(api.request), ["10 (Alpha)", "20 (Beta)"])
    assert not (again.created or again.archived or again.unarchived)


def test_project_names_are_listed_by_id_for_the_entries_that_name_a_project_only_by_id():
    api = FakeToggl([{"id": 5, "name": "10 (Alpha)", "active": True}, {"id": 6, "name": "20 (Beta)", "active": False}])
    assert TogglProjects(api.request).names_by_id() == {5: "10 (Alpha)", 6: "20 (Beta)"}


def test_toggl_projects_are_read_including_archived_ones():
    api = FakeToggl([])
    TogglProjects(api.request).existing()
    assert any("active=both" in path for _, path, _ in api.calls)


# -- config and mapping -------------------------------------------------------------------------
def test_config_accepts_a_projects_source_and_project_names_as_labels():
    config = parse_config({"projects": {"command": ["bit", "--json", "projects"], "timeout": 20}, "summary": {"use_toggl_project": True}})
    assert config.projects.command == ["bit", "--json", "projects"] and config.projects.timeout == 20
    assert config.mapping.use_toggl_project is True


def test_no_projects_section_means_no_project_sync():
    assert parse_config({}).projects is None


@pytest.mark.parametrize("data", [{"projects": {}}, {"projects": {"command": "bit"}}, {"projects": {"command": []}},
                                   {"projects": {"command": ["x"], "oops": 1}}, {"projects": {"command": ["x"], "timeout": 0}}])
def test_a_bad_projects_section_is_reported(data):
    with pytest.raises(ConfigError, match="projects"):
        parse_config(data)


def test_the_toggl_project_name_is_the_label_when_asked_for():
    now = pendulum.datetime(2026, 11, 25, 16, 0, tz="UTC")
    entry = WorkEntry(start=now, stop=now, project="10 (Alpha)")
    assert MappingConfig(use_toggl_project=True).project_for(entry) == "10 (Alpha)"
    assert MappingConfig().project_for(entry) is None
    assert MappingConfig(use_toggl_project=True).project_for(WorkEntry(start=now, stop=now)) is None


# -- when the sync runs ---------------------------------------------------------------------------
from auto_worklog.projects import ProjectSyncScheduler, SyncResult


class Clock:
    def __init__(self):
        self.now = 1000.0


def scheduler(outcomes, clock, **kwargs):
    """A scheduler whose runs happen inline and answer from `outcomes` (None = failed)."""
    calls = []

    def run():
        calls.append(clock.now)
        return outcomes.pop(0)

    return ProjectSyncScheduler(run, now=lambda: clock.now, spawn=lambda job: job(), **kwargs), calls


def test_the_first_poke_syncs_and_pokes_soon_after_a_success_do_nothing():
    clock = Clock()
    sched, calls = scheduler([SyncResult()], clock, interval=6 * 3600, retry=300)
    sched.poke()
    clock.now += 3600
    sched.poke()
    assert calls == [1000.0]


def test_a_success_is_repeated_after_the_interval():
    clock = Clock()
    sched, calls = scheduler([SyncResult(), SyncResult()], clock, interval=6 * 3600, retry=300)
    sched.poke()
    clock.now += 6 * 3600
    sched.poke()
    assert len(calls) == 2


def test_a_failure_is_retried_after_the_retry_time_but_not_before():
    clock = Clock()
    sched, calls = scheduler([None, None, SyncResult()], clock, interval=6 * 3600, retry=300)
    sched.poke()
    clock.now += 299
    sched.poke()  # too soon: a failing source (the site down, a refused sign-in) must not be hammered
    assert len(calls) == 1
    clock.now += 1
    sched.poke()
    clock.now += 300
    sched.poke()
    assert len(calls) == 3
    clock.now += 3600
    sched.poke()  # the third succeeded: now the long interval applies
    assert len(calls) == 3


def test_a_sync_that_is_still_running_is_not_started_again():
    clock = Clock()
    jobs = []
    calls = []
    sched = ProjectSyncScheduler(lambda: calls.append(1) or SyncResult(), now=lambda: clock.now, spawn=jobs.append, interval=10, retry=1)
    sched.poke()
    clock.now += 1000
    sched.poke()
    assert len(jobs) == 1  # the first has not finished
    jobs[0]()
    clock.now += 1000
    sched.poke()
    assert len(jobs) == 2


def test_a_run_that_raises_is_treated_as_a_failure_and_the_scheduler_survives():
    clock = Clock()

    def boom():
        raise RuntimeError("bit exploded")

    sched = ProjectSyncScheduler(boom, now=lambda: clock.now, spawn=lambda job: job(), interval=6 * 3600, retry=300)
    sched.poke()  # must not raise
    clock.now += 300
    sched.poke()


class _Service:
    def __init__(self, *catalogs):
        self._catalogs = list(catalogs)

    def catalogs(self):
        return self._catalogs


class _Catalog:
    def __init__(self, existing, fail=None):
        self._existing, self._fail, self.created, self.set = existing, fail, [], []

    def existing(self):
        if self._fail:
            raise self._fail
        return self._existing

    def create(self, name):
        self.created.append(name)

    def set_active(self, name, active):
        self.set.append((name, active))


def _source(monkeypatch, names):
    from auto_worklog import projects

    monkeypatch.setattr(projects.ProjectSource, "names", lambda self: names)
    return projects, projects.ProjectsConfig(command=["x"])


def test_a_project_sync_that_hits_the_hourly_limit_is_a_logged_failure_not_a_crash(monkeypatch, caplog):
    import logging

    from auto_worklog.toggl_rest import TogglQuotaError

    projects, config = _source(monkeypatch, ["10 (Alpha)"])
    service = _Service(("toggl", _Catalog({}, fail=TogglQuotaError(900))))
    with caplog.at_level(logging.WARNING):
        assert projects.run_project_sync(config, service) is None
    assert any("hourly request limit" in r.getMessage() and "project sync failed" in r.getMessage() for r in caplog.records)


def test_offline_with_no_service_that_has_projects_nothing_is_synced(monkeypatch):
    projects, config = _source(monkeypatch, ["10 (Alpha)"])
    assert projects.run_project_sync(config, _Service()) is None


def test_every_service_that_has_projects_is_kept_in_step(monkeypatch):
    projects, config = _source(monkeypatch, ["10 (Alpha)", "20 (Beta)"])
    first, second = _Catalog({"10 (Alpha)": True}), _Catalog({})
    result = projects.run_project_sync(config, _Service(("toggl", first), ("solidtime", second)))
    assert first.created == ["20 (Beta)"] and second.created == ["10 (Alpha)", "20 (Beta)"]
    assert result is not None and len(result.created) == 3


def test_a_failing_service_does_not_stop_the_others_but_the_sync_counts_as_failed(monkeypatch, caplog):
    import logging

    projects, config = _source(monkeypatch, ["10 (Alpha)"])
    broken, fine = _Catalog({}, fail=RuntimeError("down")), _Catalog({})
    with caplog.at_level(logging.WARNING):
        result = projects.run_project_sync(config, _Service(("kimai", broken), ("toggl", fine)))
    assert result is None and fine.created == ["10 (Alpha)"]  # so the scheduler tries again soon
    assert any("project sync failed for kimai" in r.getMessage() for r in caplog.records)


def test_an_empty_project_list_is_a_failure_not_a_sync_that_found_nothing_to_do():
    # `bit --json projects` printing [] (not signed in, a site that changed) must not look like success
    with pytest.raises(RuntimeError, match="empty"):
        ProjectSource([sys.executable, "-c", "print('[]')"], timeout=10).names()


def test_the_sync_log_says_how_many_projects_the_list_had(monkeypatch, caplog):
    import logging

    projects, config = _source(monkeypatch, ["10 (Alpha)", "20 (Beta)"])
    with caplog.at_level(logging.INFO):
        projects.run_project_sync(config, _Service(("toggl", _Catalog({"10 (Alpha)": True, "20 (Beta)": True}))))
    assert any("2 projects in the list" in r.getMessage() and "toggl projects synced" in r.getMessage() for r in caplog.records)


def test_a_project_sync_with_an_empty_list_reports_the_failure_and_changes_nothing(monkeypatch, caplog):
    import logging

    from auto_worklog import projects

    catalog = _Catalog({"10 (Alpha)": True})
    config = projects.ProjectsConfig(command=[sys.executable, "-c", "print('[]')"], timeout=10)
    with caplog.at_level(logging.WARNING):
        assert projects.run_project_sync(config, _Service(("toggl", catalog))) is None
    assert catalog.created == [] and catalog.set == []
    assert any("empty" in r.getMessage() and "project sync failed" in r.getMessage() for r in caplog.records)

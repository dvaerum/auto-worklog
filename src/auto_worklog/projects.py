"""Keep the Toggl projects in step with a project list another tool provides.

A configured command prints the projects as JSON (``bit --json projects`` does), and this
module makes the Toggl workspace match: a missing project is created, one that is no longer in
the list is *archived* (never deleted: that would sever it from past time entries), and an
archived one that returns is brought back. Auto-worklog knows nothing about where the list
comes from. Each Toggl project is named ``"<code> (<name>)"``, so the Toggl project name can be
used as-is by whatever consumes the day summary (see ``use_toggl_project`` in :mod:`worklog`).
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import requests

from .commandrun import run_command
from .toggl_rest import TogglApi, TogglQuotaError

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class ProjectsConfig:
    command: list[str]
    timeout: float = 60.0


def project_names(data: Any) -> list[str]:
    """``[{"code": "10", "name": "Alpha"}]`` -> ``["10 (Alpha)"]``; extra keys (``id``) are ignored."""
    if not isinstance(data, list):
        raise ValueError("the project list must be a JSON list")
    names = []
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("code"), str) or not isinstance(item.get("name"), str):
            raise ValueError(f"each project needs a text 'code' and 'name', got {item!r}")
        if not item["code"].strip() or not item["name"].strip():
            raise ValueError(f"a project needs a non-empty code and name, got {item!r}")
        names.append(f"{item['code'].strip()} ({item['name'].strip()})")
    return names


class ProjectSource:
    def __init__(self, argv: list[str], timeout: float = 60.0) -> None:
        self._argv, self._timeout = argv, timeout

    def names(self) -> list[str]:
        try:
            done = run_command(self._argv, timeout=self._timeout)
        except (OSError, subprocess.TimeoutExpired) as err:
            raise RuntimeError(f"could not run the project list command {self._argv[0]}: {err}") from err
        if done.returncode != 0:
            raise RuntimeError(
                f"the project list command {self._argv[0]} failed with exit code {done.returncode}: "
                f"{(done.stderr or done.stdout).strip()[:500]}"
            )
        try:
            names = project_names(json.loads(done.stdout))
        except (json.JSONDecodeError, ValueError) as err:
            raise RuntimeError(f"the project list from {self._argv[0]} is not the expected JSON: {err}") from err
        if not names:
            # A source that failed quietly (not signed in, a page that changed) prints [] too; that
            # must not be reported as a sync that found nothing to do.
            raise RuntimeError(f"the project list from {self._argv[0]} is empty (is it signed in?); nothing was changed")
        return names


def _key(name: str) -> str:
    return name.strip().casefold()


@dataclass
class Plan:
    create: list[str] = field(default_factory=list)
    archive: list[str] = field(default_factory=list)
    unarchive: list[str] = field(default_factory=list)


def plan_sync(existing: dict[str, bool], wanted: list[str]) -> Plan:
    """What to do so the active projects equal ``wanted``; ``existing`` maps name -> active.

    An empty ``wanted`` plans nothing: a source that failed quietly must not archive everything."""
    plan = Plan()
    if not wanted:
        return plan
    have = {_key(name): (name, active) for name, active in existing.items()}
    wanted_keys = {_key(name) for name in wanted}
    for name in wanted:
        found = have.get(_key(name))
        if found is None:
            plan.create.append(name)
        elif not found[1]:
            plan.unarchive.append(found[0])
    for key, (name, active) in have.items():
        if active and key not in wanted_keys:
            plan.archive.append(name)
    return plan


Request = Callable[..., Any]


def token_request(token: str, timeout: float = 20.0) -> Request:
    """A ``request(method, path, body=None)`` function for the Toggl REST API (quota aware)."""
    return TogglApi(token, timeout=timeout).request


class TogglProjects:
    def __init__(self, request: Request) -> None:
        self._request = request
        self._workspace: Optional[int] = None
        self._ids: dict[str, int] = {}

    def _projects_path(self) -> str:
        if self._workspace is None:
            self._workspace = self._request("GET", "/me")["default_workspace_id"]
        return f"/workspaces/{self._workspace}/projects"

    def existing(self) -> dict[str, bool]:
        """name -> active, archived projects included."""
        found = self._request("GET", self._projects_path() + "?active=both&per_page=500") or []
        self._ids = {p["name"]: p["id"] for p in found}
        return {p["name"]: bool(p.get("active", True)) for p in found}

    def names_by_id(self) -> dict[int, str]:
        """id -> name, archived projects included: what an entry's project id is looked up in."""
        found = self._request("GET", self._projects_path() + "?active=both&per_page=500") or []
        return {p["id"]: p["name"] for p in found}

    def create(self, name: str) -> None:
        self._request("POST", self._projects_path(), {"name": name, "active": True})

    def set_active(self, name: str, active: bool) -> None:
        self._request("PUT", f"{self._projects_path()}/{self._ids[name]}", {"active": active})


@dataclass
class SyncResult:
    created: list[str] = field(default_factory=list)
    archived: list[str] = field(default_factory=list)
    unarchived: list[str] = field(default_factory=list)


def sync_projects(catalog, wanted: list[str]) -> SyncResult:
    """Make one service's projects match ``wanted``; ``catalog`` is its ProjectCatalog."""
    plan = plan_sync(catalog.existing(), wanted)
    result = SyncResult()
    for name in plan.create:
        catalog.create(name)
        result.created.append(name)
    for name in plan.unarchive:
        catalog.set_active(name, True)
        result.unarchived.append(name)
    for name in plan.archive:
        catalog.set_active(name, False)
        result.archived.append(name)
    return result


def run_project_sync(config: ProjectsConfig, service) -> Optional[SyncResult]:
    """One full pass over every service whose projects can be kept in step (all the ones in use).

    None when there is nothing to keep in step (offline mode), the list is unavailable, or any
    service failed (so the scheduler tries them all again soon; syncing again changes nothing that
    is already right)."""
    catalogs = list(service.catalogs())
    if not catalogs:
        logger.debug("project sync skipped: no time service with projects")
        return None
    try:
        wanted = ProjectSource(config.command, config.timeout).names()
    except RuntimeError as err:
        logger.warning("project sync failed: %s", err)
        return None
    total, failed = SyncResult(), False
    for name, catalog in catalogs:
        try:
            result = sync_projects(catalog, wanted)
        except Exception as err:  # noqa: BLE001 - one service failing (down, refused, over its limit) must not stop the others
            logger.warning("project sync failed for %s: %s", name, err)
            failed = True
            continue
        logger.info(
            "%s projects synced (%d projects in the list): %d created, %d archived, %d restored",
            name, len(wanted), len(result.created), len(result.archived), len(result.unarchived),
        )
        total.created += result.created
        total.archived += result.archived
        total.unarchived += result.unarchived
    return None if failed else total


class ProjectSyncScheduler:
    """Decides when the sync runs. ``poke()`` is cheap and safe to call as often as you like (at
    startup and on every screen lock and unlock): it starts a sync, on a background thread, only
    when none is running, the last success is older than ``interval``, and the last attempt is
    older than ``retry``. A sync that fails (the site down, a refused sign-in) is therefore tried
    again soon but never hammered, and one that worked is repeated a few times a day.

    A "first unlock of the day" rule was tried first and missed: the service had already counted
    an earlier unlock, so the only sync was the failed one at startup and nothing ever retried.
    """

    def __init__(
        self,
        run: Callable[[], Optional[SyncResult]],
        *,
        now: Callable[[], float] = time.monotonic,
        spawn: Optional[Callable[[Callable[[], None]], None]] = None,
        interval: float = 6 * 3600,
        retry: float = 300,
    ) -> None:
        self._run, self._now = run, now
        self._spawn = spawn or (lambda job: threading.Thread(target=job, name="auto-worklog-projects", daemon=True).start())
        self._interval, self._retry = interval, retry
        self._lock = threading.Lock()
        self._running = False
        self._last_success: Optional[float] = None
        self._last_attempt: Optional[float] = None

    def poke(self) -> None:
        with self._lock:
            now = self._now()
            if self._running:
                return
            if self._last_success is not None and now - self._last_success < self._interval:
                return
            if self._last_attempt is not None and now - self._last_attempt < self._retry:
                return
            self._running = True
            self._last_attempt = now
        self._spawn(self._job)

    def _job(self) -> None:
        succeeded = False
        try:
            succeeded = self._run() is not None
        except Exception as err:  # noqa: BLE001 - a sync that blows up is a failed sync; the thread must not die with it
            logger.warning("project sync failed unexpectedly: %s", err)
        finally:
            with self._lock:
                self._running = False
                if succeeded:
                    self._last_success = self._now()

"""Toggl Track: the timer through toggl-cli, the lists through Toggl's REST API.

toggl-cli's objects never leave this module: everything comes out as :class:`WorkEntry`. Toggl's
Free plan allows 30 requests an hour, so ranges of days are one request each (see
:mod:`..toggl_rest`).
"""

from __future__ import annotations

import functools
import logging
import threading
import time
from datetime import date
from time import sleep
from typing import Mapping, Optional, Sequence

import pendulum
import requests

# noinspection PyUnresolvedReferences
from toggl import api, utils, exceptions

from ..notification import Notifications
from ..projects import TogglProjects
from ..toggl_rest import PlanRefusalError, RateLimitError, TogglApi, TogglQuotaError
from ..worklog import WorkEntry
from .base import ProjectCatalog, ServiceLookupError, ServiceUnavailableError, TokenStatus

logger = logging.getLogger(__name__)

_NETWORK_ERRORS = (requests.exceptions.ConnectionError, requests.exceptions.Timeout)


def _unavailable_when_offline(method):
    """Turn network failures of a Toggl call into ServiceUnavailableError."""

    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except _NETWORK_ERRORS as err:
            raise ServiceUnavailableError(f"{method.__name__}: {err}") from err

    return wrapper


_TRIES = 5  # server errors on a start or a stop: tried this many times, 5 s apart, then given up on
_PAUSE = 5


def _timer_call(call, probe):
    """One toggl-cli timer call. toggl-cli words every 402 as "Premium functionality" and does not pass
    the headers on, so ``probe`` (one REST call) is asked what refused it: a quota refusal raises
    TogglQuotaError from there; anything else is a plan refusal."""
    try:
        return call()
    except exceptions.TogglPremiumException as err:
        probe()
        raise PlanRefusalError(str(err)) from err


def _with_retries(what: str, call, probe):
    """Run a toggl-cli timer call, trying again after server errors a few times (not forever: the
    caller is the lock/unlock handler), and naming a 402 for what it is."""
    last = None
    for attempt in range(_TRIES):
        try:
            return _timer_call(call, probe)
        except exceptions.TogglServerException as err:
            last = err
            logger.error("Toggl (%s) - server error, try %d of %d: %s", what, attempt + 1, _TRIES, err)
            if attempt + 1 < _TRIES:
                sleep(_PAUSE)
    raise ServiceUnavailableError(f"{what}: Toggl kept answering with server errors ({last})") from last


def _entry(raw) -> WorkEntry:
    """A toggl-cli entry as a plain one (the project name and tags are only read by entries_between)."""
    # toggl-cli leaves `stop` unset (AttributeError, not None) while the timer runs.
    return WorkEntry(start=raw.start, stop=getattr(raw, "stop", None), description=raw.description or "", id=str(raw.id))


class TogglService:
    name = "toggl"
    offline = False

    def members(self) -> list["TogglService"]:
        return [self]

    # Allowed settings of a ``services`` entry in the config file.
    SETTINGS = {"token_file"}

    def __init__(self, token: Optional[str]) -> None:
        self._config = utils.Config.factory()
        self._config.api_token = token
        self._project_cache: Optional[tuple[float, dict[int, str]]] = None
        self._project_lock = threading.Lock()

    @classmethod
    def from_settings(cls, settings: Mapping[str, object], default_token: Optional[str]) -> "TogglService":
        token = default_token
        path = settings.get("token_file")
        if path:
            from pathlib import Path

            token = Path(str(path)).read_text().strip() or None
        if token is None:
            raise ValueError("toggl needs a token: set token_file in its settings, or give --token or --token-file")
        return cls(token)

    # -- the service ---------------------------------------------------------------------------
    def get_token(self) -> Optional[str]:
        return self._config.api_token

    def check(self) -> TokenStatus:
        """Check the Toggl API token with a lightweight API call."""
        token = self.get_token()
        if token is None:
            return TokenStatus.MISSING
        try:
            response = requests.get("https://api.track.toggl.com/api/v9/me", auth=(token, "api_token"), timeout=10)
        except requests.exceptions.RequestException as err:
            logger.debug("check: %s", err)
            return TokenStatus.UNREACHABLE
        if response.status_code == 200:
            return TokenStatus.VALID
        if response.status_code in (401, 403):
            return TokenStatus.INVALID
        return TokenStatus.UNREACHABLE

    @_unavailable_when_offline
    def current_entry(self) -> Optional[WorkEntry]:
        raw = _timer_call(api.TimeEntry.objects.current, self._confirm_402)
        logger.debug("current_entry: fetched from API, entry=%s", raw.id if raw else None)
        return _entry(raw) if raw is not None else None

    @_unavailable_when_offline
    def start_entry(self, description: str, start: Optional[pendulum.DateTime] = None) -> WorkEntry:
        start = start or pendulum.now()
        logger.debug("start_entry: description='%s', start=%s", description, start.to_datetime_string())

        def start_it():
            raw = api.TimeEntry.start_and_save(description=description, start=start)
            logger.debug("start_entry: created API entry with id=%s", raw.id)
            return _entry(raw)

        return _with_retries("start_entry", start_it, self._confirm_402)

    @_unavailable_when_offline
    def stop_current_entry(self, stop: Optional[pendulum.DateTime] = None) -> WorkEntry:
        stop = stop or pendulum.now()
        raw = _timer_call(api.TimeEntry.objects.current, self._confirm_402)
        if raw is None:
            raise LookupError("no Toggl entry is running")
        logger.debug("stop_current_entry: entry=%s, stop=%s", raw.id, stop.to_datetime_string())

        def stop_it():
            if raw.start > stop:
                Notifications().send_notification(
                    title="Error: Stop time < Start time",
                    message="The stop time cannot be less then the start time, "
                    "something went wrong and your need to manually set the stop time "
                    "of the current Toggl entry",
                )
            else:
                raw.stop_and_save(stop)
                logger.info("Stopped time entry (%s), at %s", raw.id, raw.stop.to_datetime_string())
            return _entry(raw)

        return _with_retries("stop_current_entry", stop_it, self._confirm_402)

    @_unavailable_when_offline
    def set_stop(self, entry: WorkEntry, stop: pendulum.DateTime) -> WorkEntry:
        raw = _timer_call(lambda: api.TimeEntry.objects.get(int(entry.id)), self._confirm_402)
        raw.stop = stop
        _timer_call(raw.save, self._confirm_402)
        return _entry(raw)

    def catalogs(self) -> Sequence[tuple[str, ProjectCatalog]]:
        return [(self.name, TogglProjects(self._api().request))] if self.get_token() else []

    # -- lists, over the REST API --------------------------------------------------------------
    def _api(self) -> TogglApi:
        return TogglApi(self.get_token())

    def _confirm_402(self) -> None:
        """Ask one REST question with a date range (so it is never answered from the /me cache): a
        refusal by the hourly limit raises TogglQuotaError with the reset time; a plain reply means it
        was not the limit."""
        today = pendulum.now().date().isoformat()
        try:
            self._api().request("GET", "/me/time_entries", params={"start_date": today, "end_date": today})
        except TogglQuotaError:
            raise
        except Exception as err:  # noqa: BLE001 - the timer's 402 is the error to report; a failed probe only leaves it a plan refusal
            logger.debug("could not confirm the timer's 402 with a REST call (%s); it stays a plan refusal", err)

    @_unavailable_when_offline
    def entries_between(self, first: date, last: date) -> list[WorkEntry]:
        """The time entries that overlap the days ``first`` to ``last``, in ONE request (Toggl's
        Free plan allows 30 an hour). It starts a day early: an entry that began the evening
        before may run into the first day."""
        zone = pendulum.now().timezone
        start = pendulum.datetime(first.year, first.month, first.day, tz=zone).subtract(days=1)
        stop = pendulum.datetime(last.year, last.month, last.day, tz=zone).add(days=1)
        try:
            found = self._api().request(
                "GET", "/me/time_entries", params={"start_date": start.isoformat(), "end_date": stop.isoformat()}
            ) or []
        except (*_NETWORK_ERRORS, TogglQuotaError, RateLimitError, PlanRefusalError):
            raise  # the decorator turns the network ones into ServiceUnavailableError; the limit says what it is
        except Exception as err:  # noqa: BLE001 - re-raised with the step named
            raise ServiceLookupError(f"listing the time entries of {first.isoformat()} to {last.isoformat()}: {err}") from err

        names: Optional[dict[int, str]] = None
        refreshed = False
        work_entries = []
        for entry in found:
            project_id = entry.get("project_id")
            project = None
            if project_id is not None:
                if names is None:
                    names = self._project_names()
                if project_id not in names and not refreshed:
                    names, refreshed = self._project_names(refresh=True), True  # a project made since the list was read
                project = names.get(project_id)
            work_entries.append(
                WorkEntry(
                    start=pendulum.parse(entry["start"]).in_timezone(zone),
                    stop=pendulum.parse(entry["stop"]).in_timezone(zone) if entry.get("stop") else None,
                    description=entry.get("description") or "",
                    project=project,
                    tags=tuple(sorted(entry.get("tags") or ())),
                    id=str(entry["id"]),
                )
            )
        return work_entries

    _PROJECT_NAMES_TTL = 600.0

    def _project_names(self, refresh: bool = False) -> dict[int, str]:
        """The workspace's projects, id -> name, read as one list and kept for a few minutes (the
        entries name their project only by id)."""
        asked = time.monotonic()
        # One list serves every caller: those asking at the same moment (the two weeks sent at
        # start-up) wait here and take what the first one read, instead of each listing the projects.
        with self._project_lock:
            cached = self._project_cache
            if cached is not None and (cached[0] >= asked or (not refresh and asked - cached[0] < self._PROJECT_NAMES_TTL)):
                return cached[1]
            try:
                names = self._fetch_project_names()
            except (*_NETWORK_ERRORS, TogglQuotaError, RateLimitError, PlanRefusalError):
                raise
            except Exception as err:  # noqa: BLE001 - re-raised with the step named
                raise ServiceLookupError(f"listing the Toggl projects: {err}") from err
            self._project_cache = (time.monotonic(), names)
            return names

    def _fetch_project_names(self) -> dict[int, str]:
        return TogglProjects(self._api().request).names_by_id()

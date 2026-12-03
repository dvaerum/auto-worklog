"""What a time-tracking service has to be, so that Toggl, solidtime, Kimai (or a plain in-memory
one) can be used, and several at once.

Everything outside ``services/`` talks to a :class:`TimeService` and to :class:`WorkEntry`, never
to a service's own library or objects. To add a service, write a class with these methods in its
own module, register it in ``services/__init__.py`` and make ``tests/service_contract.py`` pass
for it (see ``docs/services.md``).
"""

from __future__ import annotations

from enum import Enum
from typing import Optional, Protocol, Sequence, runtime_checkable
from datetime import date

import pendulum

from ..worklog import WorkEntry


class TokenStatus(Enum):
    VALID = "valid"
    INVALID = "invalid"  # the service answered 401/403: the user has to act
    UNREACHABLE = "unreachable"  # no answer or a server error: retrying later may work
    MISSING = "missing"


class ServiceUnavailableError(Exception):
    """The service could not be reached (no network, DNS failure, timeout).

    Raised instead of exiting: a dead process is restarted by systemd and fails the same way
    again, over and over, for as long as the network is down."""


class ServiceLookupError(Exception):
    """The service answered, but not with what a lookup needed; the message says which request it
    was and carries the service's own words."""


@runtime_checkable
class ProjectCatalog(Protocol):
    """The projects of one service, by name, for keeping them in step with another tool."""

    def existing(self) -> dict[str, bool]:
        """name -> active, archived projects included."""

    def create(self, name: str) -> None: ...

    def set_active(self, name: str, active: bool) -> None: ...


@runtime_checkable
class TimeService(Protocol):
    name: str
    offline: bool  # True: nothing real behind it (no account configured)

    def members(self) -> list["TimeService"]:
        """The services this one stands for: itself, or each of several used together."""

    def check(self) -> TokenStatus:
        """Can the service be used (a cheap call; never raises)."""

    def current_entry(self) -> Optional[WorkEntry]:
        """The running entry. Its ``project`` and ``tags`` may be left empty: only
        :meth:`entries_between` has to fill them in."""

    def entries_between(self, first: date, last: date) -> list[WorkEntry]:
        """Every entry that overlaps the days ``first`` to ``last``, a day early (an entry that
        began the evening before may run into the first day), in as few requests as possible."""

    def start_entry(self, description: str, start: Optional[pendulum.DateTime] = None) -> WorkEntry:
        """Start a timer at ``start`` (default now)."""

    def stop_current_entry(self, stop: Optional[pendulum.DateTime] = None) -> WorkEntry:
        """Stop the running entry at ``stop`` (default now)."""

    def set_stop(self, entry: WorkEntry, stop: pendulum.DateTime) -> WorkEntry:
        """Change when an entry ended."""

    def catalogs(self) -> Sequence[tuple[str, ProjectCatalog]]:
        """``(service name, catalog)`` for every service here that can have its projects kept in
        step; empty when none can."""


# -- questions every service answers the same way, from entries_between -------------------------
def entries_started_today(service: TimeService, now: Optional[pendulum.DateTime] = None) -> list[WorkEntry]:
    now = now or pendulum.now()
    today = now.date()
    return [e for e in service.entries_between(today, today) if e.start.date() == today]


def entries_stopped_today(service: TimeService, now: Optional[pendulum.DateTime] = None) -> list[WorkEntry]:
    """Entries that ended today, however long ago they began (9 days back at most: a timer
    forgotten over a long weekend, not a search of the whole history)."""
    now = now or pendulum.now()
    today = now.date()
    return [
        e for e in service.entries_between(today.subtract(days=9), today) if e.stop is not None and e.stop.date() == today
    ]

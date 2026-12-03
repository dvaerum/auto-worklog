"""Several time services used as one.

* Reads come from the first (the primary): it is the source of truth for what was worked on.
* Writes (start, stop, correct) go to every service. A service that fails is logged and left
  behind, the others still get the write; only the primary's failure is passed on, because the
  rest of auto-worklog decides from what the primary says.
* A service that missed a write is not repaired later: the daily summary is read from the
  primary, so a mirror that was down shows a gap until the entry is corrected by hand.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Optional, Sequence

import pendulum

from ..worklog import WorkEntry
from .base import ProjectCatalog, TimeService, TokenStatus

logger = logging.getLogger(__name__)

_SAME_START_WITHIN = pendulum.duration(seconds=60)


class MultiService:
    name = "multi"

    def __init__(self, primary: TimeService, mirrors: Sequence[TimeService] = ()) -> None:
        self._primary, self._mirrors = primary, list(mirrors)

    @classmethod
    def of(cls, services: Sequence[TimeService]) -> TimeService:
        """The one service itself, or the fan-out over several (the first is the primary)."""
        if not services:
            raise ValueError("at least one time service is needed")
        return services[0] if len(services) == 1 else cls(services[0], services[1:])

    @property
    def offline(self) -> bool:
        return getattr(self._primary, "offline", False)

    def members(self) -> list[TimeService]:
        """Every service here, the primary first."""
        return [member for service in (self._primary, *self._mirrors) for member in service.members()]

    # -- reads: the primary ---------------------------------------------------------------------
    def check(self) -> TokenStatus:
        return self._primary.check()

    def current_entry(self) -> Optional[WorkEntry]:
        return self._primary.current_entry()

    def entries_between(self, first: date, last: date) -> list[WorkEntry]:
        return self._primary.entries_between(first, last)

    # -- writes: all ----------------------------------------------------------------------------
    def start_entry(self, description: str, start: Optional[pendulum.DateTime] = None) -> WorkEntry:
        start = start or pendulum.now()  # every service starts at the same moment, not at its own "now"
        started = self._primary.start_entry(description, start)
        self._mirror("start", lambda service: service.start_entry(description, start))
        return started

    def stop_current_entry(self, stop: Optional[pendulum.DateTime] = None) -> WorkEntry:
        stop = stop or pendulum.now()
        stopped = self._primary.stop_current_entry(stop)
        self._mirror("stop", lambda service: service.stop_current_entry(stop))
        return stopped

    def set_stop(self, entry: WorkEntry, stop: pendulum.DateTime) -> WorkEntry:
        changed = self._primary.set_stop(entry, stop)

        def correct(service: TimeService) -> None:
            # The ids are each service's own, so the entry is found by when it began.
            day = entry.start.date()
            for candidate in service.entries_between(day, day):
                if abs(candidate.start - entry.start) <= _SAME_START_WITHIN and candidate.description == entry.description:
                    service.set_stop(candidate, stop)
                    return
            raise LookupError(f"no entry that began at {entry.start.to_datetime_string()} ({entry.description!r})")

        self._mirror("correction", correct)
        return changed

    def catalogs(self) -> Sequence[tuple[str, ProjectCatalog]]:
        return [*self._primary.catalogs(), *(c for mirror in self._mirrors for c in mirror.catalogs())]

    def _mirror(self, what: str, act) -> None:
        for service in self._mirrors:
            try:
                act(service)
            except Exception as err:  # noqa: BLE001 - one service being down must not stop the others (or the timer)
                logger.warning("the %s did not reach %s: %s: %s", what, service.name, type(err).__name__, err)

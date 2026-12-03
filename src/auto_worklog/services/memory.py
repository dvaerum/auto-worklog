"""A time service that lives in memory: offline mode (no account configured), and the stand-in
the tests and the contract run against."""

from __future__ import annotations

import itertools
import threading
from datetime import date
from typing import Callable, Optional, Sequence

import pendulum

from ..worklog import WorkEntry
from .base import ProjectCatalog, TokenStatus


class MemoryService:
    name = "memory"
    offline = True  # nothing real behind it: there is no summary to send, no projects to keep

    def members(self) -> list["MemoryService"]:
        return [self]

    def __init__(self, now: Callable[[], pendulum.DateTime] = pendulum.now) -> None:
        self._now = now
        self._entries: list[WorkEntry] = []
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def check(self) -> TokenStatus:
        return TokenStatus.VALID

    def current_entry(self) -> Optional[WorkEntry]:
        with self._lock:
            running = [e for e in self._entries if e.stop is None]
        return running[-1] if running else None

    def entries_between(self, first: date, last: date) -> list[WorkEntry]:
        zone = self._now().timezone
        begin = pendulum.datetime(first.year, first.month, first.day, tz=zone).subtract(days=1)
        end = pendulum.datetime(last.year, last.month, last.day, tz=zone).add(days=1)
        with self._lock:
            return [e for e in self._entries if e.start < end and (e.stop is None or e.stop > begin)]

    def start_entry(self, description: str, start: Optional[pendulum.DateTime] = None) -> WorkEntry:
        entry = WorkEntry(start=start or self._now(), stop=None, description=description, id=f"mem-{next(self._ids)}")
        with self._lock:
            self._entries.append(entry)
        return entry

    def stop_current_entry(self, stop: Optional[pendulum.DateTime] = None) -> WorkEntry:
        current = self.current_entry()
        if current is None:
            raise LookupError("no entry is running")
        return self.set_stop(current, stop or self._now())

    def set_stop(self, entry: WorkEntry, stop: pendulum.DateTime) -> WorkEntry:
        with self._lock:
            for index, known in enumerate(self._entries):
                if known.id == entry.id:
                    self._entries[index] = changed = WorkEntry(
                        start=known.start, stop=stop, description=known.description,
                        project=known.project, tags=known.tags, id=known.id,
                    )
                    return changed
        raise LookupError(f"no entry {entry.id}")

    def catalogs(self) -> Sequence[tuple[str, ProjectCatalog]]:
        return []

"""When auto-worklog tells other tools about things.

The decisions live here, the mechanics in :mod:`hooks` and the arithmetic in
:mod:`worklog`:

* every screen lock emits ``screen_locked`` and today's ``day_summary``;
* the first unlock of the day emits ``screen_unlocked`` and the *final* summary of the last
  working day (the day of the last lock before today, so weekends are covered);
* every other unlock only emits ``screen_unlocked``.

With ``week_summary`` configured all of that stays, and last week and this week are sent as well,
in one document (Monday of last week up to today), at a set time every day and on every unlock,
so a correction made anywhere in those weeks reaches the consumer without anyone asking.

A summary is cheap to repeat because whatever consumes it is expected to be idempotent
(``bit sync`` is), so it is sent after each lock instead of trying to guess when the day
really ended; requests for the same day that are still queued collapse into one.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Callable, Optional, Protocol, Sequence

import pendulum

from .config import AppConfig
from .hooks import HookRunner
from .worklog import MappingConfig, WorkEntry, summarize_day

logger = logging.getLogger(__name__)


class TrackerView(Protocol):
    def unlocks_today(self) -> int: ...

    def last_lock_before_today(self) -> Optional[date]: ...


class Integrations:
    def __init__(
        self,
        runner: HookRunner,
        mapping: MappingConfig,
        entries_for: Callable[[date], Optional[Sequence[WorkEntry]]],
        tracker: TrackerView,
        now: Callable[[], pendulum.DateTime] = pendulum.now,
        week_summary: bool = False,
        entries_between: Optional[Callable[[date, date], Optional[Sequence[WorkEntry]]]] = None,
    ) -> None:
        self._week_summary = week_summary
        self._entries_between = entries_between
        self._last_week_request: Optional[pendulum.DateTime] = None
        self._runner = runner
        self._mapping = mapping
        self._entries_for = entries_for
        self._tracker = tracker
        self._now = now

    # -- screen events ---------------------------------------------------------------------
    def on_screen_locked(self) -> None:
        at = self._now()
        self._runner.emit("screen_locked", {"state": "locked", "at": at.isoformat()})
        # The last working day is re-sent too: if its timer was fixed after the first unlock,
        # this is what carries the corrected total to the consumer (which is idempotent).
        last = self._tracker.last_lock_before_today() if self._runner.wants("day_summary") else None
        if last is not None and last != at.date():
            self._request_summary(last)
        self._request_summary(at.date())

    def on_screen_unlocked(self) -> None:
        at = self._now()
        self._runner.emit("screen_unlocked", {"state": "unlocked", "at": at.isoformat()})
        if self._tracker.unlocks_today() == 1:
            last = self._tracker.last_lock_before_today()
            if last is not None:
                self._request_summary(last)
        if self._week_summary:
            self.on_week_summary_due()

    # Toggl's Free plan allows 30 requests an hour, so the weeks are not re-sent on every unlock.
    WEEK_SUMMARY_MIN_GAP = pendulum.duration(minutes=30)

    def on_week_summary_due(self, force: bool = False) -> None:
        """Last week and this week, as one summary: the daily run (``force``) and, at most once per
        30 minutes, every unlock and the start-up."""
        now = self._now()
        if not force and self._last_week_request is not None and now - self._last_week_request < self.WEEK_SUMMARY_MIN_GAP:
            logger.debug("the weeks were sent less than 30 minutes ago; not again")
            return
        self._last_week_request = now
        self._runner.emit("day_summary", lambda: self.summary_payload(self.week_days()), key="day_summary:week")

    def week_days(self) -> list[date]:
        """Monday of last week up to today."""
        today = self._now().date()
        first = today - pendulum.duration(days=today.weekday() + 7)
        return [first + pendulum.duration(days=n) for n in range((today - first).days + 1)]

    # -- summaries --------------------------------------------------------------------------
    def _request_summary(self, day: date) -> None:
        # The lookup is a network call: it runs on the hook worker, and only if a hook wants it.
        self._runner.emit("day_summary", lambda: self.summary_payload([day]), key=f"day_summary:{day.isoformat()}")

    def summary_payload(
        self,
        days: Sequence[date],
        entries_for: Optional[Callable[[date], Optional[Sequence[WorkEntry]]]] = None,
    ) -> Optional[dict[str, Any]]:
        """The ``{"days": [...]}`` document for ``days``; None if the entries are unavailable."""
        lookup = entries_for or self._entries_for
        if entries_for is None and len(days) > 1 and self._entries_between is not None:
            # One request for the whole range; each day then picks out what overlaps it (the
            # summary clips entries to the day, so the others add nothing).
            everything = self._entries_between(days[0], days[-1])
            lookup = lambda day: everything  # noqa: E731
        now = self._now()
        entries_by_day = {}
        for day in days:
            entries = lookup(day)
            if entries is None:  # offline mode: no token, nothing to report
                logger.debug("no time entries available for %s, skipping the summary", day)
                return None
            entries_by_day[day] = entries
        # A timer left running since an earlier day is counted until midnight into every day from
        # then on, so those totals would be wrong; the days before it are not affected. A later
        # send makes up for it once the timer has been stopped.
        forgotten_since = min(
            (e.start.date() for entries in entries_by_day.values() for e in entries if e.stop is None and e.start.date() < now.date()),
            default=None,
        )
        kept = [day for day in days if forgotten_since is None or day < forgotten_since]
        if forgotten_since is not None:
            logger.warning(
                "a time entry started on %s is still running; not sending the summaries from that day on until it is stopped",
                forgotten_since.isoformat(),
            )
        if not kept:
            return None
        summaries = [summarize_day(day, entries_by_day[day], self._mapping, now).to_dict() for day in kept]
        return {"days": summaries}

    def close(self, wait: float = 10.0) -> None:
        self._runner.close(wait)


class TrackerAdapter:
    """Reads the answers :class:`Integrations` needs from the screen lock tracker."""

    def __init__(self, tracker_factory: Callable[[], Any]) -> None:
        self._tracker_factory = tracker_factory

    def unlocks_today(self) -> int:
        from .tracker import ScreenState

        return len(self._tracker_factory().from_today_only().filter(state=ScreenState.UNLOCKED))

    def last_lock_before_today(self) -> Optional[date]:
        from .tracker import ScreenState

        entry = self._tracker_factory().from_yesterday_and_backwards().last_entry(ScreenState.LOCKED)
        return entry.datetime.date() if entry is not None else None


def parse_day(text: str, today: date) -> date:
    """``today``, ``yesterday`` or ``YYYY-MM-DD``."""
    word = text.strip().lower()
    if word == "today":
        return today
    if word == "yesterday":
        return today - pendulum.duration(days=1)
    try:
        return date.fromisoformat(word)
    except ValueError:
        raise ValueError(f"not a day: {text!r} (use today, yesterday or YYYY-MM-DD)") from None


def build_integrations(
    config: AppConfig,
    *,
    tracker: TrackerView,
    service: Any,
    now: Callable[[], pendulum.DateTime] = pendulum.now,
) -> Integrations:
    """Wire the hook runner, the mapping and the time entry source together."""
    if service.offline:
        # Nothing real behind it: "no entries known" is not the same as an empty day, so no summary.
        one_day = lambda day: None  # noqa: E731
        many_days = lambda first, last: None  # noqa: E731
    else:
        one_day = lambda day: service.entries_between(day, day)  # noqa: E731
        many_days = service.entries_between
    return Integrations(
        HookRunner(config.hooks),
        config.mapping,
        one_day,
        tracker,
        now,
        week_summary=config.week_summary is not None,
        entries_between=many_days,
    )

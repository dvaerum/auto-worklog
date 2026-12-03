"""Run something once a day at a fixed time of day.

A computer that was asleep or off at that time does not catch up: the run is skipped and the
next one is tomorrow. (Catching up is the unlock's job: it sends the same summary.) The wall
clock is polled, not slept on, because a suspended computer stops monotonic clocks and the timer
must notice, on waking, that the time has long passed.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Callable, Optional

import pendulum

logger = logging.getLogger(__name__)

_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def parse_time_of_day(text: str) -> tuple[int, int]:
    """``"05:00"`` -> ``(5, 0)``; raises ValueError for anything but HH:MM (24 hours)."""
    found = _TIME.match(text) if isinstance(text, str) else None
    if not found:
        raise ValueError(f"not a time of day: {text!r} (use HH:MM, 24 hours)")
    return int(found.group(1)), int(found.group(2))


class DailyTimer:
    def __init__(
        self,
        at: str,
        fire: Callable[[], None],
        *,
        now: Callable[[], pendulum.DateTime] = pendulum.now,
        wait: Optional[Callable[[float], bool]] = None,
        poll: float = 30.0,
        grace: float = 1800.0,
    ) -> None:
        self._hour, self._minute = parse_time_of_day(at)
        self._fire, self._now = fire, now
        self._stop = threading.Event()
        # `wait(seconds)` returns True when the timer was asked to stop.
        self._wait = wait or self._stop.wait
        self._poll, self._grace = poll, grace

    def next_due(self, now: pendulum.DateTime) -> pendulum.DateTime:
        today = now.set(hour=self._hour, minute=self._minute, second=0, microsecond=0)
        return today if now < today else today.add(days=1).set(hour=self._hour, minute=self._minute)

    def run_once(self) -> Optional[bool]:
        """Wait for the next time and fire. True: fired. False: skipped (slept through it). None: stopped."""
        target = self.next_due(self._now())
        while self._now() < target:
            if self._wait(min(self._poll, max((target - self._now()).total_seconds(), 0.0))):
                return None
        late = (self._now() - target).total_seconds()
        if late > self._grace:
            logger.warning("the %02d:%02d run was skipped: the computer was not awake until %s", self._hour, self._minute, self._now().format("HH:mm"))
            return False
        try:
            self._fire()
        except Exception as err:  # noqa: BLE001 - one failed run must not end the daily timer
            logger.warning("the %02d:%02d run failed: %s", self._hour, self._minute, err)
        return True

    def start(self) -> threading.Thread:
        def loop() -> None:
            while self.run_once() is not None:
                pass

        thread = threading.Thread(target=loop, name="auto-worklog-daily", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()

"""Toggl's REST API, with its hourly request quota respected.

Toggl allows 30 requests per hour on the Free plan (240 on Starter, 600 on Premium) and answers
HTTP 402 once they are used up, with the headers ``X-Toggl-Quota-Remaining`` and
``X-Toggl-Quota-Resets-In``. toggl-cli turns every 402 into "Premium functionality on a workspace
which is not Premium", which hid for a while that a burst of day-summary lookups had simply used
up the quota. Here a 402 is named for what it is, and no further request is sent until the window
has reset: every request after the limit would only be counted again.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

import requests

API = "https://api.track.toggl.com/api/v9"


class TogglQuotaError(Exception):
    """Toggl answered 402. ``resets_in`` (seconds) is known when Toggl said so: the hourly limit."""

    expected = True  # logged as one line, not with a traceback: it is a limit, not a bug

    def __init__(self, resets_in: Optional[int], detail: str = "") -> None:
        self.resets_in = resets_in
        if resets_in is not None:
            minutes = max(1, round(resets_in / 60))
            message = f"Toggl's hourly request limit is used up (30 an hour on the Free plan); it resets in about {minutes} minutes"
        else:
            message = f"Toggl answered 402 (Payment required: the hourly request limit, or a feature the plan lacks): {detail or 'no details'}"
        super().__init__(message)


class QuotaGuard:
    """Remembers that the quota is used up, for every caller in the process."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._until = 0.0
        self._lock = threading.Lock()

    def check(self) -> None:
        with self._lock:
            left = self._until - self._clock()
        if left > 0:
            raise TogglQuotaError(int(left) + 1)

    def block(self, seconds: float) -> None:
        with self._lock:
            self._until = max(self._until, self._clock() + seconds)


DEFAULT_GUARD = QuotaGuard()


class TogglApi:
    def __init__(
        self,
        token: str,
        *,
        timeout: float = 20.0,
        send: Callable[..., Any] = requests.request,
        guard: QuotaGuard = DEFAULT_GUARD,
    ) -> None:
        self._token, self._timeout, self._send, self._guard = token, timeout, send, guard

    def request(self, method: str, path: str, body: Optional[dict] = None, params: Optional[dict] = None) -> Any:
        self._guard.check()
        response = self._send(
            method, API + path, json=body, params=params, auth=(self._token, "api_token"), timeout=self._timeout
        )
        if response.status_code == 402:
            resets = response.headers.get("X-Toggl-Quota-Resets-In")
            if resets is not None and str(resets).isdigit():
                self._guard.block(int(resets))
                raise TogglQuotaError(int(resets))
            raise TogglQuotaError(None, str(getattr(response, "text", ""))[:200])
        response.raise_for_status()
        return response.json()

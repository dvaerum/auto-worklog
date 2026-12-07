"""Toggl's REST API, with its hourly request quota respected.

Toggl allows 30 requests per hour on the Free plan (240 on Starter, 600 on Premium) and answers
HTTP 402 once they are used up, with the headers ``X-Toggl-Quota-Remaining`` and
``X-Toggl-Quota-Resets-In``. toggl-cli turns every 402 into "Premium functionality on a workspace
which is not Premium", which hid for a while that a burst of day-summary lookups had simply used
up the quota. Here a 402 is named for what it is, and no further request is sent until the window
has reset: every request after the limit would only be counted again.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any, Callable, Optional

import requests

API = "https://api.track.toggl.com/api/v9"

logger = logging.getLogger(__name__)


def quota_bucket(path: str) -> str:
    """Toggl counts /me calls and each organization's calls apart, so the count is kept per kind:
    "me" for /me..., else the first two segments (/workspaces/<id>)."""
    if path.startswith("/me"):
        return "me"
    return "/".join(path.split("?")[0].split("/")[:3])


def _quota_text(headers: Any) -> str:
    """What a reply says about the hourly quota, for the log: the only place the count is visible."""
    remaining, resets = headers.get("X-Toggl-Quota-Remaining"), headers.get("X-Toggl-Quota-Resets-In")
    if remaining is None or resets is None:
        return "quota unknown"
    return f"{remaining} left, window resets in {resets} s"


class TogglQuotaError(Exception):
    """Toggl answered 402 with a reset time: the hourly limit is used up until ``resets_in`` seconds pass."""

    expected = True  # logged as one line, not with a traceback: it is a limit, not a bug

    def __init__(self, resets_in: int) -> None:
        self.resets_in = resets_in
        minutes = max(1, round(resets_in / 60))
        super().__init__(
            f"Toggl's hourly request limit is used up (30 an hour on the Free plan); it resets in about {minutes} minutes"
        )

    @property
    def retry_after(self) -> float:
        """Seconds until a refused send is worth trying again: a margin past the reset."""
        return self.resets_in + 5.0


class PlanRefusalError(Exception):
    """Toggl answered 402 without a reset time: the plan lacks the feature, so retrying cannot help.
    The body says which feature; it is logged once and never retried or queued."""

    def __init__(self, detail: str = "") -> None:
        self.detail = detail
        super().__init__(f"Toggl refused the request (402, the plan lacks this feature): {detail or 'no details'}")


class RateLimitError(Exception):
    """A send has to wait: Toggl answered 429 (too many requests too fast), or the count of requests
    left is at or below the timer's reserve (``left`` says how many). ``retry_after`` (seconds) is
    how long to wait; the send is deferred for that long, never slept on here."""

    expected = True  # a limit, not a bug: one line in the log

    def __init__(self, retry_after: Optional[float] = None, left: Optional[int] = None) -> None:
        self.retry_after = retry_after
        self.left = left
        if left is not None:
            message = f"Toggl's hourly request count is low ({left} left), so requests wait to keep the last ones for the timer"
        else:
            message = "Toggl is rate limiting requests (429)" + (
                f"; it asks for about {round(retry_after)} seconds" if retry_after is not None else ""
            )
        super().__init__(message)


class QuotaGuard:
    """What the process knows about Toggl's quota, for every caller: that it is used up, how many
    requests the last reply said were left, and the answer of the (rarely changing) /me lookup."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._until = 0.0
        self._remaining: dict[str, int] = {}
        self._hold_until: dict[str, float] = {}
        self._resets_in: dict[str, str] = {}
        self._me: dict[str, tuple[float, Any]] = {}
        self._rate_limited_in_a_row = 0
        self._lock = threading.Lock()
        self.me_lock = threading.Lock()

    def check(self) -> None:
        """Refuse locally, without a request, while Toggl's hourly limit is used up."""
        with self._lock:
            blocked = self._until - self._clock()
        if blocked > 0:
            raise TogglQuotaError(int(blocked) + 1)

    def low(self, reserve: int, bucket: str) -> bool:
        """Whether the last known count of requests left for ``bucket`` is at or below ``reserve``."""
        with self._lock:
            known = self._remaining.get(bucket)
            return known is not None and known <= reserve

    def set_remaining(self, remaining: int, bucket: str) -> None:
        with self._lock:
            self._remaining[bucket] = remaining

    def was_held(self, bucket: str) -> bool:
        """Whether the hold on ``bucket`` has ended: then its old count is stale, and the next request
        goes ahead (its own reply sets the count again)."""
        with self._lock:
            ended = bucket in self._hold_until and self._clock() >= self._hold_until[bucket]
            if ended:
                self._remaining.pop(bucket, None)
                del self._hold_until[bucket]
            return ended

    def reset_in(self, bucket: str) -> Optional[float]:
        """Seconds until the window resets as the last reply for ``bucket`` said, if it said."""
        found = self._resets_in.get(bucket)
        return float(found) if found is not None else None

    def hold(self, bucket: str, seconds: float) -> None:
        """Remember that ``bucket`` is held for ``seconds``: callers are then refused here, without
        each one asking Toggl again."""
        with self._lock:
            self._hold_until[bucket] = self._clock() + seconds

    def held_for(self, bucket: str) -> tuple[float, Optional[int]]:
        """Seconds left of the hold on ``bucket`` (0 when none), and the count that caused it."""
        with self._lock:
            return max(0.0, self._hold_until.get(bucket, 0.0) - self._clock()), self._remaining.get(bucket)

    def block(self, seconds: float) -> None:
        with self._lock:
            self._until = max(self._until, self._clock() + seconds)

    def observe(self, headers: Any, bucket: str) -> None:
        """Note the quota headers of a reply (absent on some plans: then nothing is held back)."""
        remaining, resets = headers.get("X-Toggl-Quota-Remaining"), headers.get("X-Toggl-Quota-Resets-In")
        if remaining is not None and resets is not None and str(remaining).isdigit() and str(resets).isdigit():
            with self._lock:
                self._remaining[bucket] = int(remaining)
                self._resets_in[bucket] = str(resets)

    RATE_BASE, RATE_CAP = 30.0, 240.0

    def rate_limit_wait(self) -> float:
        """The next wait after a 429 with no Retry-After: 30 s, 60 s, 120 s, then 4 minutes, each
        within 10%. Consecutive 429s count; a successful reply starts the count again."""
        with self._lock:
            n = self._rate_limited_in_a_row
            self._rate_limited_in_a_row += 1
        return min(self.RATE_BASE * 2**n, self.RATE_CAP) * random.uniform(0.9, 1.1)

    def rate_limit_cleared(self) -> None:
        with self._lock:
            self._rate_limited_in_a_row = 0

    ME_TTL = 3600.0

    def cached_me(self, token: str) -> Any:
        with self._lock:
            found = self._me.get(token)
        return found[1] if found is not None and self._clock() - found[0] < self.ME_TTL else None

    def store_me(self, token: str, data: Any) -> None:
        with self._lock:
            self._me[token] = (self._clock(), data)


DEFAULT_GUARD = QuotaGuard()


class TogglApi:
    def __init__(
        self,
        token: str,
        *,
        timeout: float = 20.0,
        send: Callable[..., Any] = requests.request,
        guard: QuotaGuard = DEFAULT_GUARD,
        reserve: int = 8,
    ) -> None:
        self._token, self._timeout, self._send, self._guard = token, timeout, send, guard
        # Requests left in the window that these callers (summaries, the project sync) leave to the
        # Toggl timer, whose start and stop share the quota and must not wait.
        self._reserve = reserve

    def _confirm_quota(self, bucket: str) -> None:
        """Ask Toggl how many requests are left, and hold the send back while they are at or below the
        reserve (the timer's). The hold is the 4-minute wait, and the caller retries after it."""
        response = self._send("GET", API + "/me/quota", auth=(self._token, "api_token"), timeout=self._timeout)
        response.raise_for_status()
        rows = response.json() or []
        if not rows:
            return
        is_me = bucket == "me"  # /me calls are counted under no organization
        mine = [row["remaining"] for row in rows if (row.get("organization_id") is None) == is_me] or [row["remaining"] for row in rows]
        remaining = min(mine)
        # The reply to this check carries the count too: comparing the two shows whether the check itself costs a request.
        logger.debug("Toggl GET /me/quota: %s left (reserve %s); the reply itself says %s", remaining, self._reserve, _quota_text(response.headers))
        self._guard.set_remaining(remaining, bucket)
        if remaining <= self._reserve:
            # Hold until the window resets: the replies say when, so checking again only spends a request.
            # Without a reset time, fall back to the 4-minute wait.
            resets = self._guard.reset_in(bucket)
            wait = resets if resets is not None else QuotaGuard.RATE_CAP * random.uniform(0.9, 1.1)
            self._guard.hold(bucket, wait)
            raise RateLimitError(wait, left=remaining)

    def request(self, method: str, path: str, body: Optional[dict] = None, params: Optional[dict] = None) -> Any:
        if not (method == "GET" and path == "/me" and not params):
            return self._request(method, path, body, params)
        # The default workspace does not change: one lookup serves everyone, also the callers that
        # ask at the same moment (start-up does), who used to each miss the cache and send their own.
        with self._guard.me_lock:
            known = self._guard.cached_me(self._token)
            if known is not None:
                return known
            data = self._request(method, path, body, params)
            self._guard.store_me(self._token, data)
            return data

    def _request(self, method: str, path: str, body: Optional[dict], params: Optional[dict]) -> Any:
        self._guard.check()
        bucket = quota_bucket(path)
        if path != "/me/quota":
            wait, left = self._guard.held_for(bucket)
            if wait > 0:
                raise RateLimitError(wait, left=left)
            if self._guard.low(self._reserve, bucket) and not self._guard.was_held(bucket):
                self._confirm_quota(bucket)
        response = self._send(
            method, API + path, json=body, params=params, auth=(self._token, "api_token"), timeout=self._timeout
        )
        self._guard.observe(response.headers, bucket)
        logger.debug("Toggl %s %s: %s, %s", method, path, response.status_code, _quota_text(response.headers))
        if response.status_code == 402:
            resets = response.headers.get("X-Toggl-Quota-Resets-In")
            if resets is not None and str(resets).isdigit():
                self._guard.block(int(resets))
                raise TogglQuotaError(int(resets))
            raise PlanRefusalError(str(getattr(response, "text", ""))[:200])
        if response.status_code == 429:
            retry = response.headers.get("Retry-After")
            if retry is not None and str(retry).isdigit():
                raise RateLimitError(float(retry))
            raise RateLimitError(self._guard.rate_limit_wait())
        response.raise_for_status()
        self._guard.rate_limit_cleared()
        return response.json()

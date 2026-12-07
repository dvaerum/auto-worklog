"""Talking to Toggl's REST API: the hourly quota (HTTP 402) is recognised and respected."""

import pytest
import requests

from auto_worklog.toggl_rest import QuotaGuard, RateLimitError, TogglApi, TogglQuotaError


class Reply:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}
        self.text = "" if body is None else str(body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code}", response=self)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def api(replies, clock=None, guard=None):
    sent = []

    def send(method, url, **kwargs):
        sent.append((method, url, kwargs))
        return replies.pop(0)

    clock = clock or Clock()
    return TogglApi("tok", send=send, guard=guard or QuotaGuard(clock)), sent, clock


def test_a_good_reply_is_its_json():
    toggl, sent, _ = api([Reply(200, [{"id": 1}])])
    assert toggl.request("GET", "/me/time_entries", params={"start_date": "2026-11-25"}) == [{"id": 1}]
    method, url, kwargs = sent[0]
    assert url.endswith("/api/v9/me/time_entries") and kwargs["params"] == {"start_date": "2026-11-25"}
    assert kwargs["auth"] == ("tok", "api_token")


def test_402_with_the_quota_header_is_the_hourly_limit_and_says_when_it_resets():
    toggl, _, _ = api([Reply(402, "quota", {"X-Toggl-Quota-Resets-In": "1500", "X-Toggl-Quota-Remaining": "0"})])
    with pytest.raises(TogglQuotaError) as caught:
        toggl.request("GET", "/me")
    assert caught.value.resets_in == 1500
    assert "hourly" in str(caught.value) and "25 minutes" in str(caught.value)


def test_after_a_402_no_request_is_sent_until_the_window_has_reset():
    clock = Clock()
    toggl, sent, _ = api([Reply(402, "q", {"X-Toggl-Quota-Resets-In": "600"}), Reply(200, {"ok": 1})], clock)
    with pytest.raises(TogglQuotaError):
        toggl.request("GET", "/me")
    clock.now += 599
    with pytest.raises(TogglQuotaError):
        toggl.request("GET", "/me")  # refused locally: a request Toggl would only count again
    assert len(sent) == 1
    clock.now += 2
    assert toggl.request("GET", "/me") == {"ok": 1}
    assert len(sent) == 2


def test_the_block_is_shared_by_every_caller_using_the_same_guard():
    clock = Clock()
    guard = QuotaGuard(clock)
    first, sent_a, _ = api([Reply(402, "q", {"X-Toggl-Quota-Resets-In": "600"})], clock, guard)
    second, sent_b, _ = api([Reply(200, {})], clock, guard)
    with pytest.raises(TogglQuotaError):
        first.request("GET", "/me")
    with pytest.raises(TogglQuotaError):
        second.request("GET", "/workspaces/1/projects")
    assert sent_b == []


def test_a_402_without_quota_headers_is_a_plan_refusal_with_the_body_and_blocks_nothing():
    from auto_worklog.toggl_rest import PlanRefusalError

    toggl, sent, _ = api([Reply(402, "this feature needs a paid plan"), Reply(200, {"ok": 1})])
    with pytest.raises(PlanRefusalError) as caught:
        toggl.request("GET", "/me")
    assert "paid plan" in str(caught.value)
    assert toggl.request("GET", "/me") == {"ok": 1}  # a refusal is not a quota: nothing is blocked


def test_other_errors_stay_http_errors():
    toggl, _, _ = api([Reply(500, "boom")])
    with pytest.raises(requests.exceptions.HTTPError):
        toggl.request("GET", "/me")


def test_the_quota_error_is_marked_expected_so_the_log_needs_no_traceback():
    assert TogglQuotaError(60).expected is True


# -- keep headroom for the timer, and do not repeat the /me lookup ----------------------------------
def quota(remaining, resets_in=900):
    return {"X-Toggl-Quota-Remaining": str(remaining), "X-Toggl-Quota-Resets-In": str(resets_in)}


def test_low_quota_is_confirmed_with_me_quota_and_the_send_goes_when_above_the_reserve():
    clock = Clock()
    toggl, sent, _ = api(
        [Reply(200, {"a": 1}, quota(5, 900)), Reply(200, [{"organization_id": None, "remaining": 20}]), Reply(200, {"b": 2})],
        clock,
    )
    toggl.request("GET", "/me/x")
    assert toggl.request("GET", "/me/y") == {"b": 2}
    assert len(sent) == 3 and sent[1][1].endswith("/me/quota")


def test_low_quota_with_nothing_above_the_reserve_holds_until_the_window_resets_and_sends_nothing_else():
    toggl, sent, _ = api(
        [Reply(200, {"a": 1}, quota(5, 900)), Reply(200, [{"organization_id": None, "remaining": 3}])],
    )
    toggl.request("GET", "/me/x")
    with pytest.raises(RateLimitError) as caught:
        toggl.request("GET", "/me/y")
    assert len(sent) == 2 and 810 <= caught.value.retry_after <= 990


def test_plenty_of_requests_left_means_no_waiting():
    toggl, sent, _ = api([Reply(200, {"a": 1}, quota(25)), Reply(200, {"b": 2})])
    toggl.request("GET", "/x")
    assert toggl.request("GET", "/y") == {"b": 2} and len(sent) == 2


def test_without_quota_headers_nothing_is_held_back():
    toggl, sent, _ = api([Reply(200, {"a": 1}), Reply(200, {"b": 2})])
    toggl.request("GET", "/x")
    toggl.request("GET", "/y")
    assert len(sent) == 2


def test_the_default_workspace_lookup_is_made_once():
    toggl, sent, _ = api([Reply(200, {"default_workspace_id": 7})])
    assert toggl.request("GET", "/me") == {"default_workspace_id": 7}
    assert toggl.request("GET", "/me") == {"default_workspace_id": 7}
    assert len(sent) == 1


def test_a_hold_for_a_low_quota_says_so_and_does_not_claim_toggl_sent_a_429():
    """Toggl sent no 429 here: the count of requests left is at or below the timer's reserve, so
    the log must name that, or it points the reader at a limit that was never hit."""
    toggl, _, _ = api([Reply(200, {"a": 1}, quota(5, 900)), Reply(200, [{"organization_id": None, "remaining": 3}])])
    toggl.request("GET", "/me/x")
    with pytest.raises(RateLimitError) as caught:
        toggl.request("GET", "/me/y")
    message = str(caught.value)
    assert "429" not in message and "3 left" in message and "timer" in message, message
    assert caught.value.retry_after is not None


def test_a_low_me_count_holds_me_calls_but_not_workspace_calls():
    """Toggl counts /me calls and each organization's calls apart: one count per kind."""
    toggl, sent, _ = api(
        [
            Reply(200, {"a": 1}, quota(5)),
            Reply(200, {"p": 1}, quota(25)),
            Reply(200, [{"organization_id": None, "remaining": 3}], quota(4)),
        ]
    )
    toggl.request("GET", "/me/a")  # the /me count is low: 5 left
    toggl.request("GET", "/workspaces/1/projects")  # a workspace reply must not hide that
    with pytest.raises(RateLimitError):
        toggl.request("GET", "/me/b")
    assert sent[2][1].endswith("/me/quota")


def test_a_low_workspace_count_does_not_hold_me_calls():
    toggl, sent, _ = api([Reply(200, {"p": 1}, quota(25)), Reply(200, {"a": 1}, quota(5)), Reply(200, {"q": 1})])
    toggl.request("GET", "/workspaces/1/projects")
    toggl.request("GET", "/me/a")  # the /me count is now low: 5 left
    assert toggl.request("GET", "/workspaces/1/projects") == {"q": 1}  # the workspace count is not
    assert len(sent) == 3


def test_callers_asking_for_the_default_workspace_at_the_same_time_share_one_request():
    """Start-up asks /me from several threads at once; each used to miss the cache and send its own."""
    import threading
    import time

    sent = []

    def slow_send(method, url, **kwargs):
        sent.append(url)
        time.sleep(0.2)  # long enough for every thread to have asked before the first reply
        return Reply(200, {"default_workspace_id": 7}, quota(20))

    guard = QuotaGuard(Clock())
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(TogglApi("tok", send=slow_send, guard=guard).request("GET", "/me")))
        for _ in range(3)
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(sent) == 1 and results == [{"default_workspace_id": 7}] * 3


def test_a_hold_is_remembered_so_callers_do_not_each_check_again():
    clock = Clock()
    toggl, sent, _ = api(
        [
            Reply(200, {"a": 1}, quota(5)),
            Reply(200, [{"organization_id": None, "remaining": 3}]),
            Reply(200, {"ok": 1}, quota(25)),
        ],
        clock,
    )
    toggl.request("GET", "/me/a")
    with pytest.raises(RateLimitError) as first:
        toggl.request("GET", "/me/b")  # the one check
    clock.now += 60
    with pytest.raises(RateLimitError) as second:
        toggl.request("GET", "/me/c")  # held already: refused here, nothing sent
    assert len(sent) == 2
    assert second.value.retry_after < first.value.retry_after and "3 left" in str(second.value)
    clock.now += 1000  # past the window reset: the count is asked again, and now there is room
    assert toggl.request("GET", "/me/d") == {"ok": 1}
    assert len(sent) == 3  # /me/a, the one check, and /me/d: no check for the held callers


def test_a_low_count_holds_until_the_window_resets_and_does_not_check_again_meanwhile():
    """The reset time is known from the replies, so no check is needed to know when to try again:
    each check spends a request from the timer's reserve."""
    clock = Clock()
    toggl, sent, _ = api(
        [
            Reply(200, {"a": 1}, quota(5, 1500)),
            Reply(200, [{"organization_id": None, "remaining": 3}], quota(4, 1490)),
            Reply(200, {"ok": 1}, quota(25)),
        ],
        clock,
    )
    toggl.request("GET", "/me/a")
    with pytest.raises(RateLimitError) as first:
        toggl.request("GET", "/me/b")
    assert len(sent) == 2 and 1490 * 0.9 <= first.value.retry_after <= 1500 * 1.1, first.value.retry_after
    clock.now += 600
    with pytest.raises(RateLimitError):
        toggl.request("GET", "/me/c")
    assert len(sent) == 2, "held: no further check during the window"
    clock.now += 1000  # past the reset
    assert toggl.request("GET", "/me/d") == {"ok": 1}


def test_every_request_logs_the_quota_the_reply_reports(caplog):
    import logging

    toggl, _, _ = api([Reply(200, {"a": 1}, quota(25, 900))])
    with caplog.at_level(logging.DEBUG, logger="auto_worklog.toggl_rest"):
        toggl.request("GET", "/me/time_entries")
    [line] = [r.getMessage() for r in caplog.records if r.name == "auto_worklog.toggl_rest"]
    assert "GET /me/time_entries" in line and "200" in line and "25 left" in line and "900" in line, line


def test_a_reply_without_quota_headers_logs_that_the_count_is_unknown(caplog):
    import logging

    toggl, _, _ = api([Reply(200, {"a": 1})])
    with caplog.at_level(logging.DEBUG, logger="auto_worklog.toggl_rest"):
        toggl.request("GET", "/me/time_entries")
    [line] = [r.getMessage() for r in caplog.records if r.name == "auto_worklog.toggl_rest"]
    assert "quota unknown" in line, line


def test_the_me_quota_check_logs_what_it_found_and_what_the_reply_said_was_left(caplog):
    import logging

    toggl, _, _ = api(
        [
            Reply(200, {"a": 1}, quota(5, 900)),
            Reply(200, [{"organization_id": None, "remaining": 3}], quota(4, 880)),
        ]
    )
    toggl.request("GET", "/me/x")
    with caplog.at_level(logging.DEBUG, logger="auto_worklog.toggl_rest"), pytest.raises(RateLimitError):
        toggl.request("GET", "/me/y")
    lines = [r.getMessage() for r in caplog.records if r.name == "auto_worklog.toggl_rest"]
    check = [line for line in lines if "/me/quota" in line]
    assert check and "3 left" in check[0] and "4 left" in check[0], lines


def test_a_429_with_retry_after_is_deferred_not_slept_on(monkeypatch):
    """Toggl's rate limit (429) says how long to wait in Retry-After. The caller must get that
    number back to defer the send; sleeping here would hold up the unlock handler."""
    import auto_worklog.toggl_rest as toggl_rest

    slept = []
    monkeypatch.setattr(toggl_rest.time, "sleep", lambda s: slept.append(s), raising=False)
    client, _, _ = api([Reply(429, headers={"Retry-After": "12"})])
    with pytest.raises(RateLimitError) as err:
        client.request("GET", "/me/time_entries")
    assert err.value.retry_after == 12
    assert slept == []



def test_a_429_without_retry_after_backs_off_30_60_120_240_seconds_each_jittered_then_stays_at_4_minutes():
    """No Retry-After: the waits double from 30 s and cap at 4 minutes, each within 10%. A successful
    reply starts the count again. Nothing sleeps: the caller defers by the number handed back."""
    toggl, _, _ = api([Reply(429) for _ in range(6)] + [Reply(200, {"ok": 1}), Reply(429)])
    waits = []
    for _ in range(6):
        with pytest.raises(RateLimitError) as err:
            toggl.request("GET", "/me/time_entries")
        waits.append(err.value.retry_after)
    for got, base in zip(waits, [30, 60, 120, 240, 240, 240]):
        assert base * 0.9 <= got <= base * 1.1, (got, base)
    assert toggl.request("GET", "/me") == {"ok": 1}
    with pytest.raises(RateLimitError) as err:
        toggl.request("GET", "/me/time_entries")
    assert 27 <= err.value.retry_after <= 33  # the count started again after the success

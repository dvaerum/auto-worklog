"""Talking to Toggl's REST API: the hourly quota (HTTP 402) is recognised and respected."""

import pytest
import requests

from auto_worklog.toggl_rest import QuotaGuard, TogglApi, TogglQuotaError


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


def test_a_402_without_quota_headers_is_reported_with_toggls_words_and_blocks_nothing():
    toggl, sent, _ = api([Reply(402, "this feature needs a paid plan"), Reply(200, {"ok": 1})])
    with pytest.raises(TogglQuotaError) as caught:
        toggl.request("GET", "/me")
    assert caught.value.resets_in is None and "paid plan" in str(caught.value)
    assert toggl.request("GET", "/me") == {"ok": 1}  # nothing says when to stop, so the next call is tried


def test_other_errors_stay_http_errors():
    toggl, _, _ = api([Reply(500, "boom")])
    with pytest.raises(requests.exceptions.HTTPError):
        toggl.request("GET", "/me")


def test_the_quota_error_is_marked_expected_so_the_log_needs_no_traceback():
    assert TogglQuotaError(60).expected is True

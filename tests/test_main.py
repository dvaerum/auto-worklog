"""Trigger wrapper: a failing trigger is logged and swallowed, never fatal."""

import logging

from auto_worklog.__main__ import run_trigger
from auto_worklog.services.base import ServiceUnavailableError as TogglUnavailableError


def test_toggl_unavailable_is_a_warning_without_traceback(caplog):
    def trigger():
        raise TogglUnavailableError("no dns")

    with caplog.at_level(logging.DEBUG):
        run_trigger("unlock", trigger)  # must not raise

    [record] = [r for r in caplog.records if "unlock" in r.getMessage()]
    assert record.levelno == logging.WARNING
    assert record.exc_info is None


def test_unexpected_error_is_one_error_line_with_host_and_trigger_and_no_traceback(caplog):
    import socket

    def trigger():
        raise RuntimeError("bug")

    with caplog.at_level(logging.DEBUG):
        run_trigger("unlock", trigger)  # must not raise

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and errors[0].exc_info is None
    message = errors[0].getMessage()
    assert "unlock" in message and socket.gethostname() in message and "RuntimeError" in message


def test_unexpected_error_traceback_is_at_debug(caplog):
    def trigger():
        raise RuntimeError("bug")

    with caplog.at_level(logging.DEBUG):
        run_trigger("unlock", trigger)

    [debug] = [r for r in caplog.records if r.levelno == logging.DEBUG and r.exc_info]
    assert debug.exc_info[0] is RuntimeError


def test_successful_trigger_logs_nothing_above_debug(caplog):
    with caplog.at_level(logging.INFO):
        run_trigger("unlock", lambda: None)
    assert caplog.records == []


def test_the_two_weeks_are_sent_at_start_up_and_then_by_the_daily_timer(monkeypatch):
    import auto_worklog.__main__ as main_module

    calls = []

    class Integrations:
        def on_week_summary_due(self, force=False):
            calls.append("forced" if force else "sent")

    started = []

    class FakeTimer:
        def __init__(self, at, fire, jitter):
            self.at, self.fire, self.jitter = at, fire, jitter

        def start(self):
            started.append(self)

    monkeypatch.setattr(main_module, "DailyTimer", FakeTimer)

    main_module.start_week_summary(Integrations(), "05:00")

    assert calls == ["sent"]  # at start-up: the computer may have been off at the daily time, or the service just redeployed
    [timer] = started
    assert timer.at == "05:00" and timer.jitter == main_module.WEEK_SUMMARY_JITTER
    timer.fire()
    assert calls == ["sent", "forced"]  # and every day after that, whatever the 30 minute limit on start-ups and unlocks says


def test_an_expected_failure_such_as_the_hourly_limit_is_one_warning_line_not_a_traceback(caplog):
    from auto_worklog.toggl_rest import TogglQuotaError

    def trigger():
        raise TogglQuotaError(None, "limit")

    with caplog.at_level(logging.WARNING):
        run_trigger("unlock", trigger)
    [record] = [r for r in caplog.records if "unlock" in r.getMessage()]
    assert record.levelno == logging.WARNING and not record.exc_info


def test_the_retry_clock_is_the_wall_clock_so_a_sleeping_laptop_retries_when_it_wakes():
    import time

    from auto_worklog.hooks import HookConfig, HookRunner

    assert HookRunner(HookConfig(), start_thread=False)._now is time.time


def test_a_plan_refusal_is_one_error_line_and_a_notification(caplog, monkeypatch):
    import logging

    from auto_worklog import __main__ as main
    from auto_worklog.toggl_rest import PlanRefusalError

    sent = []
    monkeypatch.setattr(main, "_notify_plan_refusal", lambda name, err: sent.append((name, str(err))))

    def trigger():
        raise PlanRefusalError("this feature needs a paid plan")

    with caplog.at_level(logging.DEBUG):
        run_trigger("unlock", trigger)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and errors[0].exc_info is None
    assert len(sent) == 1 and sent[0][0] == "unlock" and "this feature needs a paid plan" in sent[0][1]

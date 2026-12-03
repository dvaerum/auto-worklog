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


def test_unexpected_error_is_logged_with_traceback_and_swallowed(caplog):
    def trigger():
        raise RuntimeError("bug")

    with caplog.at_level(logging.DEBUG):
        run_trigger("unlock", trigger)  # must not raise

    [record] = [r for r in caplog.records if "unlock" in r.getMessage()]
    assert record.levelno == logging.ERROR
    assert record.exc_info is not None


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

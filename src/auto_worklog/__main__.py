import json
import logging
import signal
import socket
import sys
from argparse import ArgumentParser
from os import environ
from pathlib import Path
import threading

import pendulum

from auto_worklog import __version__
from auto_worklog.config import AppConfig, ConfigError, load_config
from auto_worklog.integrations import TrackerAdapter, build_integrations, parse_day
from auto_worklog.projects import ProjectSyncScheduler, run_project_sync
from auto_worklog.schedule import DailyTimer

from auto_worklog.logging_config import LOG_LEVELS, resolve_log_level, setup_logging
from auto_worklog.worklog import MappingConfig, summarize_day
from auto_worklog.lock_screen_notifier import LockScreenNotifier
from auto_worklog.notification import Notifications
from auto_worklog.tracker import Tracker
from auto_worklog import services
from auto_worklog.services.base import ServiceUnavailableError, TokenStatus
from auto_worklog.toggl_rest import PlanRefusalError
from auto_worklog import logic as l

# The daily run happens this many seconds after its set time at the latest: a random delay per day.
WEEK_SUMMARY_JITTER = 30 * 60

logger = logging.getLogger(__name__)

RUNNER_ALLOWED = True


def handler(signum, _frame):
    global RUNNER_ALLOWED

    sig_name = signal.Signals(signum).name
    logger.warning("Stop signal %s (%s) was received, quits...", sig_name, signum)

    RUNNER_ALLOWED = False

    Notifications().quit()
    LockScreenNotifier().quit()


def print_current_threads(signum, _frame):
    for thread in threading.enumerate():
        logger.debug("Thread: %s - running: %s", thread.name, thread.is_alive())


signal.signal(signal.SIGINT, handler)
signal.signal(signal.SIGTERM, handler)
signal.signal(signal.SIGUSR2, print_current_threads)


def start_week_summary(integrations, at: str) -> None:
    """Send the two weeks now, and again every day at ``at`` plus a random delay.

    Now, because the daily time is easily missed: the computer was off or asleep, or the service
    has just been restarted by an upgrade."""
    run_trigger("hooks", integrations.on_week_summary_due)
    DailyTimer(at, lambda: run_trigger("hooks", lambda: integrations.on_week_summary_due(force=True)), jitter=WEEK_SUMMARY_JITTER).start()


def _notify_plan_refusal(name: str, err: Exception) -> None:
    """Tell the user a feature needs a plan upgrade; best-effort, a missing desktop must not hide the log line."""
    try:
        Notifications().send_notification("auto-worklog: Toggl plan", f"{name}: {err}")
    except Exception:  # noqa: BLE001 - the ERROR line above already says it; no desktop session is not a failure
        logger.debug("Could not send the plan-refusal notification", exc_info=True)


def run_trigger(name: str, trigger) -> None:
    """Run a trigger so that a failure is logged and never reaches the D-Bus handler."""
    try:
        trigger()
    except ServiceUnavailableError as err:
        # Expected while offline (laptop on the move, DNS not up yet): no traceback.
        logger.warning("Trigger %s skipped, a time service is unreachable: %s", name, err)
    except PlanRefusalError as err:
        logger.error("Trigger %s refused by Toggl, not retried: %s", name, err)
        _notify_plan_refusal(name, err)
    except Exception as err:
        if getattr(err, "expected", False):
            # A limit (Toggl's hourly one), not a bug: one line says it.
            logger.warning("Trigger %s skipped: %s", name, err)
        else:
            logger.error("Error in %s trigger on %s: %s: %s", name, socket.gethostname(), type(err).__name__, err)
            logger.debug("Traceback for the %s trigger failure", name, exc_info=True)


def _resolve_token(args) -> str | None:
    """Resolve the Toggl token from --token, --token-file, or environment variables.

    Precedence (first wins):
      1. --token / AUTO_WORKLOG_TOGGL_TOKEN
      2. --token-file / AUTO_WORKLOG_TOGGL_TOKEN_FILE
    """
    if args.token:
        return args.token

    if args.token_file:
        path = Path(args.token_file)
        if not path.is_file():
            logger.error("Token file does not exist: %s", path)
            sys.exit(1)
        token = path.read_text().strip()
        if not token:
            logger.error("Token file is empty: %s", path)
            sys.exit(1)
        return token

    return None


def _print_day_summary(day_text: str, service, config: AppConfig | None) -> int:
    """``--print-day-summary``: the document a ``day_summary`` hook would receive."""
    if service.offline:
        logger.error("--print-day-summary needs a time service (--token or --token-file, or services in the config)")
        return 2
    try:
        day = parse_day(day_text, pendulum.today().date())
    except ValueError as err:
        logger.error("%s", err)
        return 2
    try:
        entries = service.entries_between(day, day)
    except ServiceUnavailableError as err:
        logger.error("The time service is unreachable: %s", err)
        return 1
    mapping = config.mapping if config else MappingConfig()
    summary = summarize_day(day, entries or [], mapping, pendulum.now())
    print(json.dumps({"days": [summary.to_dict()]}, indent=2))
    return 0


def main():
    global RUNNER_ALLOWED

    arg_parser = ArgumentParser()

    arg_parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )

    arg_parser.add_argument(
        "--log-level",
        type=str,
        required=False,
        default=None,
        choices=LOG_LEVELS + ["OFF"],
        help="Console (stderr) log level; OFF disables. Overrides AUTO_WORKLOG_LOG_LEVEL and the config file",
    )

    arg_parser.add_argument(
        "--log-file",
        type=str,
        required=False,
        default=environ.get("AUTO_WORKLOG_LOG_FILE", None),
        help="Path to log file (or set AUTO_WORKLOG_LOG_FILE)",
    )

    arg_parser.add_argument(
        "--log-file-level",
        type=str,
        required=False,
        default=environ.get("AUTO_WORKLOG_LOG_FILE_LEVEL", "DEBUG"),
        choices=LOG_LEVELS,
        help="File log level (or set AUTO_WORKLOG_LOG_FILE_LEVEL)",
    )

    token_group = arg_parser.add_mutually_exclusive_group()
    token_group.add_argument(
        "--token",
        type=str,
        required=False,
        default=environ.get("AUTO_WORKLOG_TOGGL_TOKEN", None),
        help="Toggl API token (or set AUTO_WORKLOG_TOGGL_TOKEN)",
    )
    token_group.add_argument(
        "--token-file",
        type=str,
        required=False,
        default=environ.get("AUTO_WORKLOG_TOGGL_TOKEN_FILE", None),
        help="Path to a file containing the Toggl API token "
        "(or set AUTO_WORKLOG_TOGGL_TOKEN_FILE)",
    )

    arg_parser.add_argument(
        "--auto-answer",
        type=str,
        required=False,
        nargs="+",
        default=[
            answer
            for answer in environ.get("AUTO_WORKLOG_AUTO_ANSWER", "").split(",")
            if answer in l.AutoAnswer.__members__
        ],
        choices=list(l.AutoAnswer.__members__.keys()),
        help="Auto answer to questions",
    )
    arg_parser.add_argument(
        "--config",
        type=str,
        required=False,
        default=environ.get("AUTO_WORKLOG_CONFIG", None),
        help="JSON file with hooks and the project mapping (or set AUTO_WORKLOG_CONFIG)",
    )
    arg_parser.add_argument(
        "--print-day-summary",
        metavar="DAY",
        required=False,
        help="print the day_summary JSON for DAY (today, yesterday or YYYY-MM-DD) and exit; "
        "pipe it into a consumer to try the mapping, e.g. `... | bit sync --dry-run`",
    )
    args = arg_parser.parse_args()

    config: AppConfig | None = None
    config_error: ConfigError | None = None
    if args.config:
        try:
            config = load_config(args.config)
        except ConfigError as err:
            config_error = err  # logged once logging is set up, below

    console_level, level_source = resolve_log_level(
        args.log_level, environ.get("AUTO_WORKLOG_LOG_LEVEL"), config.log_level if config else None
    )
    setup_logging(
        console_level=console_level,
        log_file=args.log_file,
        file_level=args.log_file_level,
    )
    logger.info("Log level %s (from the %s)", console_level, level_source)

    if config_error is not None:
        logger.error("%s", config_error)
        sys.exit(2)

    logger.debug(
        "Startup: console_level=%s, log_file=%s, file_level=%s",
        console_level,
        args.log_file or "disabled",
        args.log_file_level,
    )

    if args.auto_answer:
        auto_answer = l.AutoAnswer(sum([l.AutoAnswer[x] for x in args.auto_answer]))
        logger.info("Auto answer: %r", auto_answer)
        l.set_auto_answer(auto_answer)
    else:
        logger.info("Auto answer: %s", l.AutoAnswer.disabled)

    token = _resolve_token(args)
    try:
        service = services.build(config.services if config else (), token)
    except (ValueError, OSError) as err:
        logger.error("Cannot set up the time service: %s", err)
        sys.exit(2)
    services.set_service(service)
    if args.print_day_summary:
        sys.exit(_print_day_summary(args.print_day_summary, service, config))

    if service.offline:
        logger.debug("Startup: no time service configured, running in offline mode")
    for member in service.members():
        logger.debug("Startup: checking %s...", member.name)
        status = member.check()
        if status is TokenStatus.VALID:
            logger.info("%s is ready", member.name)
        elif status is TokenStatus.INVALID:
            # Needs the user: the credentials were rejected.
            logger.error("%s rejected the credentials (invalid or revoked)", member.name)
            Notifications().send_notification(
                title="Auto Worklog",
                message=f"{member.name} rejected the credentials. Time entries will not be synced there.",
            )
        else:
            # Transient: no network yet, or the service is down. Nothing to fix.
            logger.warning("%s is unreachable, time entries may not be synced there", member.name)

    tracker = Tracker()

    def safe_first_unlock_today():
        run_trigger("first_unlock_today", l.first_unlock_today)

    def safe_unlock():
        run_trigger("unlock", l.unlock)

    def safe_lunch_break():
        run_trigger("lunch_break", l.check_for_lunch_break_when_unlocking)

    lock_screen_notifier = LockScreenNotifier()
    lock_screen_notifier.subscribe_to_lock_notification(tracker.trigger_screen_locked)

    lock_screen_notifier.subscribe_to_unlock_notification(
        tracker.trigger_screen_unlocked
    )
    lock_screen_notifier.subscribe_to_unlock_notification(safe_first_unlock_today)
    lock_screen_notifier.subscribe_to_unlock_notification(safe_unlock)
    lock_screen_notifier.subscribe_to_unlock_notification(safe_lunch_break)

    # Registered last so the tracker has recorded the event, and the Toggl triggers above have
    # had their say (they may fix a forgotten timer), before anything is sent to hooks.
    integrations = None
    if config is not None and any(config.hooks.commands.values()):
        integrations = build_integrations(config, tracker=TrackerAdapter(Tracker), service=service)
        lock_screen_notifier.subscribe_to_lock_notification(
            lambda: run_trigger("hooks", integrations.on_screen_locked)
        )
        lock_screen_notifier.subscribe_to_unlock_notification(
            lambda: run_trigger("hooks", integrations.on_screen_unlocked)
        )
        logger.info("Hooks enabled for: %s", ", ".join(sorted(e for e, c in config.hooks.commands.items() if c)))
        if config.week_summary is not None:
            at = config.week_summary.at.strftime("%H:%M")
            start_week_summary(integrations, at)
            logger.info("Last week and this week are sent at start-up, every day at %s (plus up to 30 minutes, drawn daily) and on every unlock", at)

    if config is not None and config.projects is not None:
        # Poked at startup and on every lock and unlock; the scheduler decides whether a sync is
        # due, so a failed one (the site down) is retried and a good one repeated.
        project_sync = ProjectSyncScheduler(lambda: run_project_sync(config.projects, service))
        lock_screen_notifier.subscribe_to_lock_notification(lambda: run_trigger("projects", project_sync.poke))
        lock_screen_notifier.subscribe_to_unlock_notification(lambda: run_trigger("projects", project_sync.poke))
        project_sync.poke()
        logger.info("Toggl projects follow: %s", config.projects.command[0])

    safe_first_unlock_today()
    safe_unlock()
    safe_lunch_break()

    if RUNNER_ALLOWED:
        logger.info("Ready")
        lock_screen_notifier.join()
        Notifications().join()

    tracker.save()
    if integrations is not None:
        integrations.close()  # let queued hooks finish (bounded) before the process ends


if __name__ == "__main__":
    main()

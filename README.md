# Auto Worklog

Automatic work time tracking via screen lock/unlock detection on Linux, with optional Toggl integration and desktop notifications.

## How it works

The service listens for D-Bus screen lock/unlock signals and triggers Toggl time entries accordingly. Every lock/unlock event is persisted to `~/.cache/auto-worklog/` so state survives restarts.

### Triggers

| Event | What happens |
|---|---|
| **First unlock of the day** | Detects no Toggl entry is running. Asks (or auto-starts) a new "Working" entry backdated to the unlock time minus 5 min. |
| **Forgot to stop yesterday** | A Toggl entry from a previous day is still running. Asks (or auto-stops) it at the last screen-lock time from that day. Then proceeds with the first-unlock flow above. |
| **Unlock after lock** | Screen unlocked but no Toggl entry is running (you stopped it manually, or it was stopped by another trigger). Asks (or auto-starts) a new entry from the unlock time. Only fires after the first unlock of the day. |
| **Lunch break** | After unlocking between 11:40 and 13:45, checks for a lock/unlock gap of 10-35 min. If found, asks (or auto-splits) the current entry: stops at break start, starts a new one at break end. |

Every trigger shows a desktop notification. Without auto-answer the notification has a button and waits for your response. With auto-answer it acts immediately and shows an informational notification instead.

### Auto-answer modes

Each mode controls whether its trigger acts automatically or asks first:

| Mode | Trigger it controls |
|---|---|
| `forgot_to_stop_yesterday` | Stop yesterday's still-running entry |
| `first_unlock_today` | Start a new entry on first unlock |
| `unlock` | Start a new entry on subsequent unlocks |
| `lunch_break` | Split the current entry around the detected break |

## Usage

```bash
auto-worklog [OPTIONS]
```

| Option | Env var | Default | Description |
|---|---|---|---|
| `--token` | `AUTO_WORKLOG_TOGGL_TOKEN` | | Toggl API token |
| `--token-file` | `AUTO_WORKLOG_TOGGL_TOKEN_FILE` | | Path to file containing the token |
| `--auto-answer` | `AUTO_WORKLOG_AUTO_ANSWER` | | Auto-answer modes (comma-separated) |
| `--log-level` | `AUTO_WORKLOG_LOG_LEVEL` | `INFO` | Console level (journald under systemd, else stderr); `OFF` to disable |
| `--log-file` | `AUTO_WORKLOG_LOG_FILE` | | Path to log file (always with timestamps) |
| `--log-file-level` | `AUTO_WORKLOG_LOG_FILE_LEVEL` | `DEBUG` | File log level |

`--token` and `--token-file` are mutually exclusive. CLI args take precedence over env vars.

### Logging

Under systemd, records go to journald's native socket: each record is one journal entry (a
traceback is not split into lines) and `PRIORITY` follows the Python level, so `level:error`
queries work. `urllib3` and `toggl` are held at `WARNING` even with `--log-level DEBUG`.

If Toggl is unreachable the triggers are skipped with a warning and the service keeps running;
a rejected token (401/403) is an error and shows a notification.

## Home Manager

```nix
services.auto-worklog = {
  enable = true;
  tokenFile = config.sops.secrets.toggl-token.path;  # or environmentFile for KEY=VALUE
  autoAnswer = { forgotToStopYesterday = true; firstUnlockToday = true; unlock = true; lunchBreak = true; };
  logLevel = "INFO";          # OFF to disable console
  logFile = "/tmp/auto-worklog.log";
  logFileLevel = "DEBUG";
};
```

## Hooks

Auto-worklog can run commands on events (`screen_locked`, `screen_unlocked`, `day_summary`),
piping each event to them as JSON, so other tools can react without any code for each other. The
`day_summary` event maps the day's Toggl entries to projects and merges them into one total per
project; `bit sync` (from the separate bit-client tool) reads exactly that
document and registers it in BIT, so a hook of `["bit", "sync", "--data", "{{json}}"]` (the event is
passed as an argument) is all the integration there is.
See [docs/hooks.md](docs/hooks.md) for the config, the event formats and the rules.

## Time services

Everything that talks to a time-tracking service (the timer, the day's entries, the projects) goes
through one small interface, so Toggl, solidtime or Kimai can be used, and several at once: the
first is read from, every one is written to. See [docs/services.md](docs/services.md) for how
that works and how to add a service.

## License

MIT

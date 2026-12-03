# Hooks: telling other tools what happened

Auto-worklog can run commands when things happen, so other tools can react without
auto-worklog (or the tool) having any code for the other. A hook is a command with arguments
(an argument list, no shell); placeholders in the arguments are filled in from the event, and its
output goes to the journal.

```nix
services.auto-worklog = {
  # register each day's time in BIT: the command is `bit sync --data '<the event as JSON>'`
  hooks.day_summary = [ [ "${pkgs.bit-client}/bin/bit" "sync" "--data" "{{json}}" ] ];
  summary.rules = [
    { togglProject = "Alpha"; project = "10"; }
    { description = "^support"; project = "30"; }
    { tag = "internal"; project = "30"; }
  ];
  summary.defaultProject = null;     # entries no rule matches are listed, not sent
  environmentFile = "/run/secrets/auto-worklog.env";   # holds BIT_COOKIE_FILE=... for `bit`
};
```

Without Nix, pass `--config file.json` (or `AUTO_WORKLOG_CONFIG`):

```json
{"hooks": {"day_summary": [["bit", "sync", "--data", "{{json}}"]]},
 "hook_timeout": 60,
 "summary": {"rules": [{"toggl_project": "Alpha", "project": "10"}],
             "default_project": null, "comments": "descriptions",
             "ignore_descriptions": ["Working"]}}
```

A typo in an event name or a key fails at startup with a message listing what is valid.

## Events and how a command receives them

Every event is one JSON document:

```json
{"version": 1, "event": "day_summary", "time": "2026-11-25T16:02:11+01:00", "host": "laptop", ...}
```

A command can take it in whichever way suits it:

* **as arguments**, with `{{name}}` placeholders in the configured argument list:

  | placeholder | value | events |
  |---|---|---|
  | `{{json}}` | the whole event as one JSON argument | all |
  | `{{event}}`, `{{host}}`, `{{time}}` | the envelope fields | all |
  | `{{state}}`, `{{at}}` | `locked`/`unlocked` and when | `screen_locked`, `screen_unlocked` |
  | `{{date}}` | the day (`YYYY-MM-DD`) of a one-day summary | `day_summary` |

  Single braces are literal, so JSON, shell `${VAR}` and jq programs in arguments need no escaping.
  A placeholder that the event does not offer is rejected at startup; `{{date}}` on a summary of
  several days skips that run with a warning.
* **on stdin**, as the same JSON document;
* **in the environment**: `AUTO_WORKLOG_EVENT` and `AUTO_WORKLOG_HOST`.

| event | extra fields | sent |
|---|---|---|
| `screen_locked` | `state`, `at` | on every lock |
| `screen_unlocked` | `state`, `at` | on every unlock |
| `day_summary` | `days` (below) | after every lock, for today **and** the last working day; and on the first unlock of the day for the last working day (`week_summary`, below, adds to this) |

### `day_summary`

```json
{"days": [{"date": "2026-11-25", "complete": false,
           "entries": [{"project": "10", "minutes": 270, "comment": "planning; review"},
                       {"project": "30", "minutes": 75, "comment": "support ticket 12"}],
           "unmapped": [{"description": "lunch chat", "project": "Social", "minutes": 20}]}]}
```

This is the neutral format `bit sync` reads (`days[].entries[]` with `project`, `minutes`,
`comment`; `bit sync --data '<json>'` takes it as an argument); extra fields such as `complete` and `unmapped` are ignored by it, so the two
programs fit together with no glue.

**Mapping and merging.** Each Toggl entry is mapped to a project *label* by the first rule
whose conditions all hold (`togglProject` and `tag` ignore case, `description` is a regular
expression searched in the text); entries no rule matches use `defaultProject`, or are listed
under `unmapped` and left out of `entries`. Entries with the same label are merged into one total
for the day, rounded to the minute once per total. One project all day gives one entry; task
switching across projects gives one entry per project. Entries are clipped to the day at
midnight, and an entry still running counts up to now. The comment lists the distinct
descriptions (`comments = "none"` leaves it empty; `Working`, which auto-worklog creates
itself, is left out).

**Why it is sent so often.** The day's end cannot be known, so a summary follows every lock and
the consumer is expected to be idempotent (`bit sync` is: the same document twice changes
nothing). The last working day is re-sent on each lock as well, so a correction made after the
first unlock (fixing a forgotten timer) reaches the consumer. The last working day is the day
of the last lock before today, so weekends and holidays are handled.

**Forgotten timers.** If a timer that started before today is still running, it would be counted
until midnight into every day from then on and sent as a wrong total. So the days **from the day it
started** are held back, with a warning that says which day; the days before it are still sent (a
two-week summary loses only the spoiled days, not all of them). The next send after the timer has
been stopped has the right totals.

## Sending the whole two weeks (`week_summary`)

```json
{"week_summary": {"at": "05:00"}}
```

(`services.auto-worklog.weekSummary.at = "05:00";` in the Home Manager module.) Everything above
stays as it is, and this is added:

| When | What is also sent |
|---|---|
| every day at the given time, plus a random delay of up to 30 minutes (drawn once per day, so several computers do not all call Toggl and BIT at the same moment) | one `day_summary` with every day from Monday of last week up to today |
| every start of auto-worklog (a restart after an upgrade too) | the same, unless the weeks were sent in the last 30 minutes |
| every unlock | the same, unless the weeks were sent in the last 30 minutes |

A computer that is asleep or off at the moment of that run skips it (it does not catch up later
in the day; the next unlock sends the same summary anyway). The consumer must be idempotent
and should be told to leave weeks that were closed in the meantime alone: for `bit sync` that
is `--ignore-closed-weeks`. Toggl's Free plan allows only 30 requests an hour (Starter 240, Premium 600) and answers
HTTP 402 when they are used up, so a run is two requests (the entries of both weeks in one, and the
project list, kept for ten minutes), the start-up and unlock sends keep 30 minutes apart, and after
a 402 no request is sent until Toggl's window has reset (the log says when). The daily run is never
held back. Nothing is lost to the limit: a send Toggl refused (also when only a few requests are
left, which are kept for the timer's start and stop, as they share the quota) waits for the window
to reset and is then tried again, up to five times, and a newer send for the same thing replaces it.
The waiting sends are in memory: a restart sends the weeks again anyway.

## Keeping Toggl projects in step with another tool

`projects.command` is a command that prints a JSON list of projects (`bit --json projects`
does): `[{"code": "10", "name": "Alpha"}]`. auto-worklog makes the Toggl workspace match,
naming each project `"<code> (<name>)"`: missing ones are created, ones no longer listed are
**archived, never deleted** (that would cut them off from past entries) and returning ones are
restored. It runs at startup and is checked on every lock and unlock: a sync that worked is
repeated after 6 hours, one that failed (the site down, a refused sign-in) is retried after 5
minutes. It runs off the event thread, and a failing command only logs a warning. An empty list changes nothing, so a quietly failing
source cannot archive everything.

With `summary.use_toggl_project` an entry's Toggl project name is its label whenever no rule
matches, so the summary hands `bit sync` the very names that were created: no mapping table.

```json
{"projects": {"command": ["bit", "--json", "projects"]}, "summary": {"use_toggl_project": true}}
```

## Behaviour of hooks

* Hooks never block auto-worklog: events are queued and run one after another on a worker
  thread. A failing, missing or hanging command (killed after `hook_timeout`) is logged as a
  warning and skipped; the rest still run.
* Queued `day_summary` requests for the same day collapse into one, and the Toggl lookup only
  happens if a `day_summary` hook is configured.
* In offline mode (no time service configured) there is no `day_summary`.
* Stdout of a hook is logged at info level, so `bit sync`'s report is in the journal.

## Trying it

`auto-worklog --token-file … --config config.json --print-day-summary yesterday` prints the
`day_summary` document for a day (`today`, `yesterday` or `YYYY-MM-DD`) and exits, so the mapping can
be checked, and the consumer previewed with the same arguments a hook would use:

```console
$ auto-worklog --token-file ~/toggl --config config.json --print-day-summary yesterday
$ bit sync --dry-run --data "$(auto-worklog --token-file ~/toggl --config config.json --print-day-summary yesterday)"
```

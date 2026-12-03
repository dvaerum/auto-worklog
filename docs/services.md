# Time services: Toggl now, solidtime and Kimai next, several at once

auto-worklog starts and stops a timer when you unlock and lock the screen, reads the day's entries
for the summary it sends to other tools, and keeps project lists in step. All of that goes through
one small interface, a **time service**, so which service it is does not matter to the rest of the
code.

```
 logic.py (unlock/lock decisions)      integrations (day summaries)      project sync
                        \                        |                         /
                         v                       v                        v
                                 TimeService   (services/base.py)
        ___________________________|______________________________
       |                |                  |                       |
  MultiService     TogglService       MemoryService          <your service>
  first = primary  toggl-cli + REST   offline mode, tests    one new file
  writes to all
```

## Using more than one at the same time

```json
{"services": [
  {"kind": "toggl", "token_file": "/run/secrets/toggl"},
  {"kind": "solidtime", "url": "https://time.example", "token_file": "/run/secrets/solidtime"}
]}
```

* The **first** service is the primary: entries are *read* from it (the summary, "is a timer
  running", forgotten timers).
* Starts, stops and corrections are *written* to **every** service, at the same moment. A
  correction finds the matching entry in each by when it began, since their ids are their own.
* A service that fails is logged and skipped, the others still get the write. A mirror that was
  down shows a gap until the entry is fixed there by hand; nothing repairs it later.
* The projects of every service that has projects are kept in step with the list from `bit`.
* With no `services` entry, a `--token` / `--token-file` means one Toggl service (as before), and
  with neither auto-worklog is offline, on the in-memory service.

## What a service has to do

| Method | |
|---|---|
| `check()` | can it be used: `TokenStatus.VALID`, `INVALID`, `UNREACHABLE` or `MISSING` (never raises) |
| `current_entry()` | the running entry, or None |
| `entries_between(first, last)` | every entry that overlaps those days, a day early, **in as few requests as possible** |
| `start_entry(description, start=None)` | start a timer |
| `stop_current_entry(stop=None)` | stop the running one |
| `set_stop(entry, stop)` | correct when an entry ended |
| `catalogs()` | `[(name, ProjectCatalog)]` if its projects can be kept in step, else `[]` |
| `members()`, `offline` | `[self]` and `False` (the multi service and the in-memory one differ) |

Entries are `WorkEntry` (`worklog.py`): `id` (a string), `start`, `stop` (None while running),
`description`, `project` (a name) and `tags`. Nothing outside a service's own module sees its
library's objects. Unreachable means raising `ServiceUnavailableError` (the caller logs one line and
carries on), anything else the service says no to `ServiceLookupError` with its own words.

Rate limits are the service's business: Toggl's Free plan allows 30 requests an hour and says so
with HTTP 402 (see `toggl_rest.py`). A service that can be told to wait raises an exception with
`expected = True` and `retry_after` (seconds), and a send that hit it is kept and tried again then.

## Adding a service

1. `src/auto_worklog/services/<name>.py`: a class with the methods above, `SETTINGS` (the keys its
   entry in the config may have) and `from_settings(settings, default_token)` that builds it
   (raise `ValueError` for a missing setting: it is reported at start-up).
2. Register it: one line in `BACKENDS` in `services/__init__.py`.
3. `tests/test_service_<name>.py`: subclass `ServiceContract` (`tests/service_contract.py`) and
   say how to build one against a fake of its server. Those tests are the definition of done.
4. Tests for what is special about it (its errors, its limits, how it names projects).

`services/toggl.py` is the worked example; `services/memory.py` is the smallest one.

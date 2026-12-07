# Plan: Toggl errors and logging

Source: VictoriaLogs for IT-04027, IT-03415, IT-04061 (last 5 days), three parallel code
investigations, and the official Toggl docs (`toggl/toggl_api_docs`, v9 Swagger at
`engineering.toggl.com/assets/files/api-7f35f822...json`).

Each fix starts with a failing test (red), then the smallest change that passes (green), then
cleanup (refactor). Full suite must pass after each cycle.

## Status

| # | Item | State |
|---|------|-------|
| 1 | Running-timer crash | **Done.** Committed `5f0ce45`, pushed. |
| 2 | 402 = plan refusal (no reset time), 429 = rate limit, `/me/quota` pre-check | **Done.** 0.8.2 to 0.8.5. |
| 3 | Error logging (one line + traceback at DEBUG) | **Done.** 0.8.6, then one shared `log_failure` helper for triggers and hooks (0.8.9). |
| 4 | Missed entries since the crash | **Dropped** (not feasible). |
| 5 | Three lunch-break tests failing | **Done.** Missing `time-machine` (commit `f527c3d`). |
| 6 | Log level in the config file | **Done.** Python 0.8.7, home-manager 0.8.8. Module evaluated with stub options; generated config accepted by `load_config`. The full `home-manager build` is still to run in the config repo. |

## 1. Running-timer crash (done)

- **Cause:** toggl-cli leaves `TimeEntry.stop` unset (plain `AttributeError`) while a timer
  runs. `services/toggl.py:_entry()` read it directly, so both unlock triggers failed.
- **Fix:** `getattr(raw, "stop", None)`.
- **Tests:** `tests/test_service_toggl.py::test_a_running_entry_without_a_stop_attribute_is_read_as_none`.

## 2. Toggl HTTP errors: 402 and 429

The official docs say:

- **402** = the plan lacks the feature (`feature_not_available`, `invoicing_plan_required`, and so on).
  Retrying does not help until the plan changes.
- **429** = rate limit. Back off. The docs say the window is about 1 request/second and that
  the `/me/quota` endpoint reports `remaining`.
- No official source mentions an hourly 402 or the `X-Toggl-Quota-Resets-In` header. That
  behaviour in `toggl_rest.py` is unverified.

### Decided

- **402 (plan refusal):** log once at ERROR, send a desktop notification, do not retry, and do
  not queue the write. The entry is dropped (the user recovers any such entry by hand).
- **429 (rate limit):** honour `Retry-After` when present. Otherwise exponential backoff with
  jitter, capped. Never sleep in the unlock handler: defer the send through the existing
  `hooks.py` `retry_after` path.

### Red tests

- `tests/test_toggl_rest.py::test_a_429_with_retry_after_is_deferred_not_slept_on` (written,
  currently fails with ImportError because `RateLimitError` does not exist yet).
- `test_a_402_is_a_plan_refusal_not_retried`: a second request after a 402 sends again only
  if the plan changed. Replaces the current block-for-reset behaviour.
- `test_a_plan_refusal_is_notified_once`: notification sent, one ERROR line, no traceback.
- `test_a_429_without_retry_after_backs_off_then_defers`: 4 retries, waits 30 s, 60 s, 120 s,
  240 s each ±10%; after the fourth retry the send is deferred.
- `test_a_send_is_held_when_remaining_is_zero`: with `remaining` at 0, no send goes out and the
  send is deferred.
- `test_quota_is_checked_only_when_remaining_is_at_or_below_the_reserve`: normal sends make no
  `/me/quota` request.
- `test_a_deferred_send_goes_out_once_remaining_is_above_zero`: retried every 4 minutes, sent
  on the first check that shows room.

### Green (to do)

1. Add `RateLimitError` (with `retry_after`, `expected = True`).
2. Map 429 to it in `TogglApi.request`.
3. Replace the 402 handling: raise a plan-refusal error with no `retry_after`.
4. Add the notification call on that path, reusing `notification.py`.
5. Confirm `hooks.py` defers `RateLimitError` on `retry_after` (it already does for
   `TogglQuotaError`).

### Also in scope for this area

- `services/toggl.py:61` maps the timer's 402 to `TogglQuotaError` but never touches
  `QuotaGuard`. After the change it should raise the plan-refusal error instead.
- **`/me/quota` pre-check (in scope):** read `remaining` from `GET /me/quota` before sending.
- **When to check:** only when the last known `remaining` is at or below the reserve (8). Normal
  sends make no extra request.
- **When `remaining` is 0:** do not send. Defer through the existing `hooks.py` retry path. On
  each retry, check `/me/quota` first and send only once `remaining` is above 0. Retry every
  4 minutes (the 429 cap), with no limit: the send goes out once the window has room. Log a
  WARNING while it waits. Never drop it.
- **Memory correction:** `~/.claude/projects/-home-dvv-github-com-dvaerum-auto-worklog/memory/project_toggl_free_quota.md`
  states 402 = hourly quota. Update once this lands.

## 3. Error logging

- `__main__.py:78` logs the full traceback at ERROR for every trigger failure.
- **Red:** `tests/test_main.py::test_trigger_failure_is_one_error_line_with_host_and_name`
  (one ERROR record, host and trigger name in the message, no `exc_info`).
- **Red:** `test_trigger_traceback_is_at_debug` (a DEBUG record carries `exc_info`).
- **Green:** log one ERROR line with `socket.gethostname()` and the exception type; log the
  traceback at DEBUG with `exc_info=True`.
- Optional: the same split in `hooks.py:249-252`, with a test in `tests/test_hooks.py`.
- Per-host log level already works via `AUTO_WORKLOG_LOG_LEVEL` / `--log-level`. A config-file
  setting would be a new feature and needs a decision.

## 4. Missed entries: auto-reconcile (dropped)

Dropped. Reason: not feasible. The pending queue, Yes/No proposals and gap detection were
planned together; the gap detection cannot reliably tell a real missing entry from one that
was never meant to exist, so it would propose wrong corrections.

Consequence: a write that fails is logged, not queued. Entries lost during the crash window
(IT-04027, IT-03415) are not recovered by the tool. Recovering them is a separate decision.

## 5. Pre-existing failures

Three tests in `tests/test_logic.py` fail on the untouched code:
`test_a_lunch_break_that_was_not_registered_is_registered_when_asked`,
`test_before_twenty_to_twelve_there_is_no_lunch_break_to_look_for`,
`test_a_lunch_break_inside_an_entry_that_was_stopped_late_moves_that_entrys_stop`.
Investigate separately; they are not caused by this plan.

## 6. Log level in the config file (decided)

- **Precedence (highest first):** `--log-level` flag, `AUTO_WORKLOG_LOG_LEVEL` env var,
  `log_level` in the config JSON, default `INFO`. The flag and env var are for manual runs.
- **Startup log:** the effective level and its source (flag, env, config, or default) is logged
  once at INFO.
- **Home-manager module:** `programs.auto-worklog.logLevel` writes `log_level` into the config
  JSON. The service command no longer passes `--log-level`. The module sets the level one way only.
- **Config is always generated** when the module is on, so the service always gets `--config`.

Red tests (to write):
- `tests/test_config.py::test_log_level_is_read_from_the_config_file`
- `test_an_unknown_log_level_in_the_config_fails_at_startup` (matches the existing typo check)
- `test_flag_overrides_env_overrides_config` (precedence)
- `test_the_effective_log_level_and_its_source_are_logged_at_startup`

## Decisions log

No open questions remain.

1. ~~429 backoff numbers~~ Decided: 4 retries before deferring, with a 4-minute cap on each wait.
   Waits double from a 30 s base: 30 s, 60 s, 120 s, 240 s (about 7.5 minutes in total),
   each randomised by ±10%, then defer.
2. ~~Memory correction~~ Decided: update `project_toggl_free_quota.md` once section 2 lands.
3. ~~`/me/quota` pre-check~~ Decided: in scope now, part of section 2.


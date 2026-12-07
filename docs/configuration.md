# Configuration

All `*_PATH` variables support `~` expansion.

## Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `TRACKER_DB_PATH` | `~/.local/share/timecraft-tracker/usage.db` | raw `usage_log` database (local mode only; in IPC mode the daemon owns it) |
| `TRACKER_SOCKET_PATH` | `/run/timecraft/timecraft.sock` | daemon socket the IPC mode (managed) sends its `activity.*` operations to |
| `TRACKER_LOG_PATH` | `~/.local/share/timecraft-tracker/tracker.log` | log file (`--dev` logs to stderr); empty value = stderr — the packaged unit sets it so journald captures the logs |
| `TRACKER_POLL_INTERVAL` | `2` | poll-fallback cadence, seconds (fractions allowed: `0.5`) |
| `TRACKER_HEARTBEAT_INTERVAL` | `0` (disabled) | periodic `last_seen` bump, seconds |
| `TRACKER_SUSPEND_GAP_THRESHOLD` | `max(poll * 5, 30)` | wall-clock gap treated as suspend, seconds |
| `TRACKER_DBUS_WAIT` | `30` | startup wait for the extension service, seconds |
| `TRACKER_DBUS_CALL_TIMEOUT` | `2` | timeout of every blocking D-Bus call, seconds (dbus-python's default is 25) |
| `TRACKER_LOCK_TTL` | `1` | freshness of a ScreenSaver probe, seconds |
| `TRACKER_LOCK_PROBE_TTL` | `60` | backoff before re-probing a lock source that errored (ScreenSaver or login1), seconds |
| `TRACKER_LOCK_HINT_TTL` | `60` | how long a login1/ScreenSaver lock disagreement is believed before the hint is demoted as stale, seconds |
| `TRACKER_LOCK_SIM` | *(unset = off)* | path to a JSON file with `{"locked": bool, "locked_hint": bool}`; when set, the lock probe takes both votes from that file instead of the buses — lets a test lock and unlock a running daemon without a desktop session (corroboration and caching behave as in a live run; a malformed file falls back to the buses) |
| `TRACKER_SAMPLE_MIN_INTERVAL` | `0.05` | minimum gap between two signal-driven samples, seconds |
| `TRACKER_TOUCH_INTERVAL` | `5` | minimum gap between `last_seen` writes from `observe()`, seconds (`0` = every poll) |
| `TRACKER_REAP_INTERVAL` | `30` | dead-instance reap cadence, seconds — independent of the heartbeat |
| `TRACKER_SNAPSHOT_INTERVAL` | `60` | background re-enumeration of never-focused windows, seconds (`0` disables) |
| `TRACKER_STATS_LOG_INTERVAL` | `30` | cadence of the `Sampling:` DEBUG summary, seconds |
| `TRACKER_OUTAGE_GRACE` | `5` | how long a silent extension keeps streams open before they are bounded, seconds |

## CLI flags

| Flag | Description |
| --- | --- |
| `--dev` | temp-dir DB, stderr logs, no D-Bus wait |
| `--db-path PATH` | override `TRACKER_DB_PATH` |
| `--log-path PATH` | override `TRACKER_LOG_PATH` |
| `--log-level LEVEL` | set verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`; defaults to `INFO` (or `DEBUG` with `--dev`) |
| `--poll-interval N` | override poll cadence; fractions allowed (`0.25`), must be > 0 |
| `--heartbeat-interval N` | override heartbeat |
| `--no-wait` | skip startup D-Bus wait |
| `--no-subscribe` | poll-only mode (no signal subscription) |

Set `--log-level` independently from the database path; for example,
`./wayland-usage-tracker.py --log-level DEBUG` enables debug logs while
continuing to use the configured `TRACKER_DB_PATH`.

## State file permissions

The usage database, its WAL sidecars, and `tracker.log` are created
owner-only (`0600` files, `0700` directories), and existing regular files
are tightened to `0600` on every start — the collector's history must not
be readable by other local accounts. Creation modes are explicit, so the
behaviour is identical under any invoking shell's umask; `main()` also
sets `umask 0077` to match the shipped unit's `UMask=0077`. Symlinks and
device nodes are never created, tightened, or followed, which keeps
`--log-path /dev/stderr` working unchanged.

The packaged service additionally sets `RefuseManualStop=yes`, so a plain
`systemctl --user stop timecraft-tracker` is refused — see
[`workflows.md`](workflows.md) for the deliberate-stop escape hatch.

## Focus capture

The poll loop is driven by a **GLib main loop** whenever PyGObject is
available, which is what makes the signal subscriptions real: dbus-python
only dispatches `FocusChanged` / `ActiveChanged` / `PrepareForSleep`
receivers from a running GLib context, so before that the subscribers
were registered but never fired. A focus switch now samples immediately
instead of waiting out the poll timeout; without PyGObject the tracker
logs a warning and falls back to the poll-only driver.

Signal bursts are coalesced (`SampleThrottle`): one leading sample, one
trailing sample, never closer together than `TRACKER_SAMPLE_MIN_INTERVAL`
— an alt-tab storm must not become a `Get()` storm, and the last state of
a burst is always observed. The poll interval is only the **ceiling**:
it bounds how long a focus change can stay invisible when signals are
unavailable (extension disabled, no GLib, `--no-subscribe`).

What the log says about sampling:

| Line | Meaning |
| --- | --- |
| `Focus: app.x (...)` (INFO) | new focus event row appended |
| `Focus unchanged: ...` (DEBUG) | sample taken, nothing changed (steady state) |
| `No focused window ...` (DEBUG) | sample taken, extension answered, nothing focused |
| `Sampling: samples=… focus_rows=… duplicates=…` (DEBUG) | periodic summary — watch the unchanged ratio while reproducing a fast-switching session |
| `Focused-window extension unavailable …` (WARNING) | outage: streams held open, bounded after `TRACKER_OUTAGE_GRACE`, never written as `unfocused` |

## Timestamps

| Column | Unit |
| --- | --- |
| `focus_events.focus_time` | epoch **milliseconds** (`now_ms()`) |
| `usage_log.start_time` / `last_seen` | epoch **seconds** |

Milliseconds so two switches inside one second stay distinguishable: with
second resolution the derived duration `MAX(0, next.focus_time -
focus_time)` was `0`, so sub-second focus was recorded and then billed as
nothing. Every collector `now` argument is milliseconds and is narrowed
(`// 1000`) at each `usage_log` write; cadence bookkeeping (suspend gap,
outage grace, heartbeats) stays in seconds because it is compared against
float wall-clock deltas. The desktop reader half of this contract lives in
`timecraft-desktop-linux` (`feat/millisecond-focus-time`).

## Resource budgets

| Budget | Value | How it holds |
| --- | --- | --- |
| RSS | `< 30 MB` | stdlib + dbus only, one SQLite connection, per-monitor dicts, GLib imported lazily only when the GLib driver runs; enforced by `test_rss_under_30mb_after_stress` (VmHWM probe) and by the stress phase of `tools/resource-budget.py` |
| CPU | `< 0.5%` | event-wait loop, zero busy-waiting; signals wake early, poll is the ceiling; enforced by `test_nfr1_resource_budget` (mean `utime+stime` over a stable-mode window) |

`tools/resource-budget.py` runs both budgets headlessly in one go — see
[Workflows](workflows.md). It also reports, but never asserts, the peak
footprint of the full `main()` loop: that run includes the PyGObject/GLib
runtime (`load_glib()` costs ≈ 11 MB of shared libraries and typelibs which a
poll-only run never pays), while NFR-1's gate is the stress probe above. On
current hardware the stress path peaks around 22 MB and the full loop around
34 MB; treat the second figure as a trend indicator, not as the NFR verdict.

## Service overrides

```bash
systemctl --user edit timecraft-tracker
# [Service]
# Environment="TRACKER_POLL_INTERVAL=5"
```

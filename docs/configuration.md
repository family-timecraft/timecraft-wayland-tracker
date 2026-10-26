# Configuration

All `*_PATH` variables support `~` expansion.

## Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `TRACKER_DB_PATH` | `~/.local/share/timecraft-tracker/usage.db` | raw `usage_log` database |
| `TRACKER_LOG_PATH` | `~/.local/share/timecraft-tracker/tracker.log` | log file (`--dev` logs to stderr) |
| `TRACKER_POLL_INTERVAL` | `2` | poll-fallback cadence, seconds |
| `TRACKER_HEARTBEAT_INTERVAL` | `0` (disabled) | periodic `end_time` bump, seconds |
| `TRACKER_SUSPEND_GAP_THRESHOLD` | `max(poll * 5, 30)` | wall-clock gap treated as suspend, seconds |
| `TRACKER_DBUS_WAIT` | `30` | startup wait for the extension service, seconds |

## CLI flags

| Flag | Description |
| --- | --- |
| `--dev` | temp-dir DB, stderr logs, no D-Bus wait |
| `--db-path PATH` | override `TRACKER_DB_PATH` |
| `--log-path PATH` | override `TRACKER_LOG_PATH` |
| `--log-level LEVEL` | set verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`; defaults to `INFO` (or `DEBUG` with `--dev`) |
| `--poll-interval N` | override poll cadence |
| `--heartbeat-interval N` | override heartbeat |
| `--no-wait` | skip startup D-Bus wait |
| `--no-subscribe` | poll-only mode (no signal subscription) |

Set `--log-level` independently from the database path; for example,
`./wayland-usage-tracker.py --log-level DEBUG` enables debug logs while
continuing to use the configured `TRACKER_DB_PATH`.

## Resource budgets

| Budget | Value | How it holds |
| --- | --- | --- |
| RSS | `< 30 MB` | stdlib + dbus only, one SQLite connection, per-monitor dicts; enforced by `test_rss_under_30mb_after_stress` (VmHWM probe) |
| CPU | `< 0.5%` | 2 s event-wait loop, zero busy-waiting; signals wake early, poll is the ceiling |

## Service overrides

```bash
systemctl --user edit timecraft-tracker
# [Service]
# Environment="TRACKER_POLL_INTERVAL=5"
```

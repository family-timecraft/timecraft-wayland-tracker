# Workflows

## Test

```bash
python3 -m py_compile wayland-usage-tracker.py   # syntax gate
python3 -m pytest tests/ -q                      # headless, no GNOME needed
python3 tools/resource-budget.py                 # NFR-1: peak RSS + CPU budgets
python3 tools/dbus-mock-runner.py --mode scripted  # synthetic scenario
python3 tools/dbus-mock-runner.py --mode rapid --count 500  # zero dropped
python3 tools/dbus-mock-runner.py --mode fuzz --count 500 --seed 0  # lock/idle
```

Coverage: WAL + `busy_timeout` pragmas, prepared `insert_window_session()`,
same-monitor switch, 500-event rapid-switch stress (zero dropped),
multi-monitor accumulator, lock/unlock, sleep/resume, suspend-gap,
PID-liveness reaping, heartbeat, signal-vs-poll semantics, 4-reader +
writer multi-process WAL stress (zero `database is locked`), RSS probe,
NFR-1 resource budgets — stress peak RSS `< 30 MB` plus stable-mode mean
CPU `< 0.5%` (`test_resource_budget.py` drives
`tools/resource-budget.py`, which also prints the informational full-loop
peak), `--dev` arg parsing. D-Bus boundary (`wait_for`,
`is_screen_locked`, `get_current_active_window`, `get_visible_windows`,
`recover_visible_sessions`, `subscribe_focus_changed`) via
`tests/conftest.py:mock_bus` (scripted JSON, no session bus).

Also covered: signal-burst coalescing and driver wiring
(`test_sample_throttle.py`), lock-cache TTL/backoff
(`test_lock_cache.py`), lock sources (login1 `LockedHint` corroboration,
stale-hint demotion, subscription + unlock logging, extension-vs-lock
disagreement: `test_lock_sources.py`), skipped-switch observability
(`test_observability.py`), extension-outage accounting (`test_outage.py`),
poll-step ordering (`test_step_order.py`), millisecond focus timestamps
(`test_time_units.py`), and cadence configuration (`test_config.py`).

## Debug

```bash
./wayland-usage-tracker.py --dev   # foreground, stderr logs
gdbus call --session --dest org.gnome.Shell.Extensions.FocusedWindow \
  --object-path /org/gnome/Shell/Extensions/FocusedWindow \
  --method org.gnome.Shell.Extensions.FocusedWindow.Get
sqlite3 ~/.local/share/timecraft-tracker/usage.db \
  "SELECT * FROM usage_log ORDER BY id DESC LIMIT 20;"
journalctl --user -u timecraft-tracker -f
```

## Service

```bash
systemctl --user status timecraft-tracker
systemctl --user restart timecraft-tracker
```

A crash or `kill -9` restarts the collector within `RestartSec` (5 s); a
deliberate `systemctl --user stop timecraft-tracker` does not — the unit
sets `RefuseManualStop=yes`, so tracking stays down until it is started
again. The escape hatch for a legitimate pause is:

```bash
systemctl --user stop --force timecraft-tracker
```

Knowing the bypass is equivalent: a `systemctl --user` drop-in under
`~/.config/systemd/user/`, `systemctl --user mask timecraft-tracker`, or
killing the user manager itself all defeat the refusal.

## Style

Python stdlib only (`dbus` system package excepted). Type hints on
helpers, `logger.exception` + sentinel returns on D-Bus paths, idempotent
schema (`CREATE TABLE IF NOT EXISTS`, additive `ALTER TABLE` guarded by
`OperationalError`). No third-party dependencies without approval.

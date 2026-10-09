# Workflows

## Test

```bash
python3 -m py_compile wayland-usage-tracker.py   # syntax gate
python3 -m pytest tests/ -q                      # headless, no GNOME needed
```

Coverage: WAL + `busy_timeout` pragmas, prepared `insert_window_session()`,
same-monitor switch, 500-event rapid-switch stress (zero dropped),
multi-monitor accumulator, lock/unlock, sleep/resume, suspend-gap,
PID-liveness reaping, heartbeat, signal-vs-poll semantics, 4-reader +
writer multi-process WAL stress (zero `database is locked`), RSS probe,
`--dev` arg parsing.

## Debug

```bash
./wayland-usage-tracker.py --dev                                    # foreground, stderr logs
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

## Style

Python stdlib only (`dbus` system package excepted). Type hints on
helpers, `logger.exception` + sentinel returns on D-Bus paths, idempotent
schema (`CREATE TABLE IF NOT EXISTS`, additive `ALTER TABLE` guarded by
`OperationalError`). No third-party dependencies without approval.

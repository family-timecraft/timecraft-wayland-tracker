# Overview

Usage Capture daemon for TimeCraft. Terms below (Usage Session,
Active Session, Monitor Key) follow the shared domain glossary of the
reference prototype.

## Topology

```mermaid
flowchart LR
  EXT["focused-window-dbus@local<br/>Get / GetVisibleWindows / FocusChanged"] -->|"D-Bus JSON (subscriber + 2s poll fallback)"| TRK["wayland-usage-tracker.py<br/>SessionCollector"]
  TRK -->|"prepared insert_window_session()"| DB[("usage.db<br/>usage_log (WAL)")]
  LCK["org.gnome.ScreenSaver<br/>+ org.freedesktop.login1"] -->|"ActiveChanged / PrepareForSleep"| TRK
```

## Session lifecycle

At most one Active Session per Monitor Key
(`id:<monitor_id>`, else `conn:<monitor_connector>`, else `unknown`).
A focus switch closes only the previous session on the same monitor;
sessions on other visible monitors stay open (inactive) until their PID
dies, the screen locks, or the host sleeps.

Close reasons (exhaustive): `same-monitor-focus-switch`, `focus-lost` /
`focus-lost-on-monitor`, `screen-locked`, `suspend-resume`, `pid-dead`,
`recovery-not-visible`, `recovery-window-changed`, `shutdown`.

Lock/sleep handling is layered: `FocusChanged` / `ActiveChanged` /
`PrepareForSleep` signal subscribers wake the loop immediately, while the
2 s poll remains the fallback heartbeat; wall-clock suspend-gap detection
(`max(poll_interval * 5, 30)` s) covers sleeps where signals never fire.

## D-Bus contract (extension side)

- `org.gnome.Shell.Extensions.FocusedWindow.Get()` → JSON `focused`
  window (`app_id`, `title`, `pid`, `sandboxed_app_id`,
  `monitor_index`, `monitor_connector`) or `{focused: false}`.
- `GetVisibleWindows()` → JSON list of the same shape (one per visible
  window, `focused` flag set) for unlock/resume recovery.
- Signal `FocusChanged(json)` on focus or title change.

All D-Bus failures degrade to sentinels (`None` / `[]` / unlocked) and
are logged at debug — the daemon never crashes on a transient bus error.

## Persistence

`open_db()` sets `journal_mode=WAL`, `busy_timeout=5000`,
`synchronous=NORMAL`. Every Usage Session is written through the single
prepared statement `INSERT_WINDOW_SESSION_SQL` via
`insert_window_session()`; closes are `UPDATE ... SET end_time`
guarded by `end_time IS NULL`, so sessions are immutable except for
close/heartbeat. See [Configuration](configuration.md) and
[Workflows](workflows.md).

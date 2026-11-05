# Overview

Usage Capture daemon for TimeCraft. Terms below (Usage Session,
Active Session, Monitor Key) follow the shared domain glossary of the
reference prototype.

## Topology

```mermaid
flowchart LR
  EXT["extension<br/>Get / GetVisibleWindows"] -->|"D-Bus JSON"| TRK["tracker.py<br/>SessionCollector"]
  TRK -->|"insert_window_session()"| DB[("usage.db (WAL)")]
  LCK["ScreenSaver + login1"] -->|"lock / sleep signals"| TRK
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

The poll itself consults two independent sources: `ScreenSaver.GetActive()`
on the session bus, and the logind `LockedHint` property on the system bus —
gnome-shell writes the latter in `ScreenShield._setLocked()`, about a second
before the shield reports active, so a lock neither signal nor probe has
registered yet still counts. A hint that keeps disagreeing with a live
`GetActive()` for longer than `TRACKER_LOCK_HINT_TTL` is demoted as stale
instead of freezing focus accounting. When the extension's bus name
disappears while every lock probe still answers "unlocked", the daemon logs
one WARNING per episode and accounts an outage — never an invented lock
(observed 2026-11-04 22:59:55).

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

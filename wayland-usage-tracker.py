#!/usr/bin/env python3
"""TimeCraft Wayland session collector daemon (unprivileged).

Usage Capture context: polls the GNOME Shell ``focused-window-dbus@local``
extension over D-Bus, maintains one active :term:`Usage Session` per
:term:`Monitor Key`, and persists raw sessions into ``usage.db`` (WAL).

Behavioral reference: ``wayland-usage-tracker-old/wayland-usage-tracker.py``
(immutable). Tag derivation lives downstream (Tag Processing context) and is
deliberately *not* performed here — ``usage_log`` is the contract.

Features (per issue #3):

* D-Bus ``FocusChanged`` subscriber with ``--poll-interval`` (default 2 s)
  poll-fallback heartbeat via :class:`SignalWakeup`.
* Active/inactive multi-monitor accounting keyed by :func:`monitor_key`.
* Lock handling via ``org.gnome.ScreenSaver`` / ``org.freedesktop.ScreenSaver``
  ``ActiveChanged`` + polling fallback; sleep handling via
  ``org.freedesktop.login1`` ``PrepareForSleep`` + wall-clock suspend-gap
  detection (no dependency on signals firing around suspend).
* Atomic WAL persistence: ``journal_mode=WAL``, ``busy_timeout=5000``,
  ``synchronous=NORMAL``; single prepared statement
  :func:`insert_window_session`.
* ``--dev`` mode: temp-dir DB, stderr logging, short D-Bus wait.
"""

from __future__ import annotations

import argparse
import logging
import os
import pwd
import signal
import sqlite3
import sys
import tempfile
import threading
import time

try:
    import dbus
    from dbus.mainloop.glib import DBusGMainLoop
except Exception:  # pragma: no cover - headless CI has no dbus mainloop
    dbus = None  # type: ignore[assignment]
    DBusGMainLoop = None  # type: ignore[assignment]

import json

# === Configuration ===

DEFAULT_DB_PATH = "~/.local/share/timecraft-tracker/usage.db"
DEFAULT_LOG_PATH = "~/.local/share/timecraft-tracker/tracker.log"


def get_env_path(var: str, default: str) -> str:
    path = os.environ.get(var, default)
    if path.startswith("~/"):
        path = os.path.expanduser(path)
    return path


DB_PATH = get_env_path("TRACKER_DB_PATH", DEFAULT_DB_PATH)
LOG_FILE = get_env_path("TRACKER_LOG_PATH", DEFAULT_LOG_PATH)
POLL_INTERVAL = int(os.environ.get("TRACKER_POLL_INTERVAL", "2"))
HEARTBEAT_INTERVAL = int(os.environ.get("TRACKER_HEARTBEAT_INTERVAL", "0"))
SUSPEND_GAP_THRESHOLD = int(
    os.environ.get("TRACKER_SUSPEND_GAP_THRESHOLD", str(max(POLL_INTERVAL * 5, 30)))
)
DBUS_SERVICE_WAIT = int(os.environ.get("TRACKER_DBUS_WAIT", "30"))

try:
    CURRENT_USER = pwd.getpwuid(os.getuid()).pw_name
except Exception:
    CURRENT_USER = os.environ.get("USER", "unknown")

# Apps never logged (per business-rules.md#1.6).
IGNORE_APPS = {"", "gnome-shell", "gjs", "org.gnome.Shell"}

FOCUSED_BUS_NAME = "org.gnome.Shell.Extensions.FocusedWindow"
FOCUSED_OBJECT_PATH = "/org/gnome/Shell/Extensions/FocusedWindow"
FOCUSED_IFACE = "org.gnome.Shell.Extensions.FocusedWindow"

logger = logging.getLogger("timecraft-tracker")

# Prepared statement for all Usage Session inserts (single write path).
INSERT_WINDOW_SESSION_SQL = """
INSERT INTO usage_log
(app_id, app_name, start_time, executable_path, sandbox_type, pid, username,
 monitor_id, monitor_connector)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

CLOSE_SESSION_SQL = """
UPDATE usage_log
SET end_time = ?
WHERE app_id = ? AND start_time = ?
  AND ((monitor_id = ?) OR (monitor_id IS NULL AND ? IS NULL))
  AND ((monitor_connector = ?) OR (monitor_connector IS NULL AND ? IS NULL))
  AND end_time IS NULL
"""


# === Database ===

def init_db(db_path: str | None = None) -> None:
    """Create ``usage_log`` schema idempotently with WAL pragmas."""
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = open_db(path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                app_id TEXT NOT NULL,
                app_name TEXT,
                start_time INTEGER NOT NULL,
                end_time INTEGER,
                executable_path TEXT,
                sandbox_type TEXT,
                pid INTEGER,
                username TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_start ON usage_log(start_time)")
        for col, col_type in (("monitor_id", "INTEGER"), ("monitor_connector", "TEXT")):
            try:
                conn.execute(f"ALTER TABLE usage_log ADD COLUMN {col} {col_type}")
            except sqlite3.OperationalError:
                pass  # column already exists
        conn.commit()
    finally:
        conn.close()


def open_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open ``usage.db`` with WAL + busy_timeout for multi-process safety."""
    path = db_path or DB_PATH
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def insert_window_session(
    conn: sqlite3.Connection,
    app_id: str,
    app_name: str | None,
    start_time: int,
    executable_path: str | None,
    sandbox_type: str | None,
    pid: int | None,
    username: str,
    monitor_id: int | None,
    monitor_connector: str | None,
) -> int:
    """Insert one Usage Session via the prepared statement; return row id.

    The statement text is fixed (``INSERT_WINDOW_SESSION_SQL``) so SQLite can
    reuse the prepared query plan across the hot poll loop.
    """
    cur = conn.execute(
        INSERT_WINDOW_SESSION_SQL,
        (
            app_id,
            app_name,
            int(start_time),
            executable_path,
            sandbox_type,
            pid,
            username,
            monitor_id,
            monitor_connector,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


# === Process / sandbox helpers ===

def get_executable_path(pid: int | None) -> str | None:
    try:
        if not pid:
            return None
        return os.readlink(f"/proc/{pid}/exe")
    except (OSError, FileNotFoundError):
        return None


def is_pid_alive(pid: int | None) -> bool:
    if not pid:
        return True
    return os.path.exists(f"/proc/{pid}")


def determine_sandbox_type(
    executable_path: str | None, sandboxed_app_id: str | None
) -> str:
    if sandboxed_app_id:
        if "flatpak" in sandboxed_app_id.lower():
            return "flatpak"
        elif "snap" in sandboxed_app_id.lower():
            return "snap"
    if executable_path:
        if "/snap/" in executable_path:
            return "snap"
        elif "/var/lib/flatpak/" in executable_path:
            return "flatpak"
        elif "wine" in executable_path.lower() or ".exe" in executable_path.lower():
            return "wine"
    return "native"


# === D-Bus access (poll path; each failure returns a sentinel, never raises) ===

def _session_bus():  # pragma: no cover - requires live session bus
    if dbus is None:
        raise RuntimeError("dbus module unavailable")
    if DBusGMainLoop is not None:
        try:
            DBusGMainLoop(set_as_default=True)
        except Exception:
            pass
    return dbus.SessionBus()


def wait_for_dbus_service(timeout: int = DBUS_SERVICE_WAIT) -> bool:
    start = time.time()
    while time.time() - start < timeout:
        try:
            bus = _session_bus()
            proxy = bus.get_object(FOCUSED_BUS_NAME, FOCUSED_OBJECT_PATH)
            iface = dbus.Interface(proxy, FOCUSED_IFACE)
            json.loads(str(iface.Get()))
            logger.info("D-Bus service found and responding")
            return True
        except Exception as e:
            logger.debug("Waiting for D-Bus service: %s", e)
            time.sleep(2)
    logger.error("D-Bus service not available after %d seconds", timeout)
    return False


def is_screen_locked() -> bool:
    """Poll ScreenSaver state; unknown service means unlocked (sentinel False)."""
    if dbus is None:
        return False
    for service, path, iface in (
        ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver"),
        (
            "org.freedesktop.ScreenSaver",
            "/org/freedesktop/ScreenSaver",
            "org.freedesktop.ScreenSaver",
        ),
    ):
        try:
            bus = _session_bus()
            proxy = bus.get_object(service, path)
            active = bool(dbus.Interface(proxy, iface).GetActive())
            logger.debug("is_screen_locked: service=%s GetActive()=%s", service, active)
            return active
        except Exception as e:
            logger.debug("is_screen_locked: service=%s unavailable: %s", service, e)
            continue
    return False


def get_current_active_window() -> tuple:
    """Return focused-window tuple or all-None sentinel on any failure."""
    try:
        bus = _session_bus()
        proxy = bus.get_object(FOCUSED_BUS_NAME, FOCUSED_OBJECT_PATH)
        iface = dbus.Interface(proxy, FOCUSED_IFACE)
        data = json.loads(str(iface.Get()))
        if not data.get("focused"):
            return None, None, None, None, None, None, None
        app_id = data.get("app_id", "")
        title = data.get("title", "")
        pid = data.get("pid")
        sandboxed_app_id = data.get("sandboxed_app_id")
        monitor_id = data.get("monitor_index", None)
        monitor_connector = data.get("monitor_connector", None)
        executable_path = None
        sandbox_type = "unknown"
        if pid:
            executable_path = get_executable_path(pid)
            sandbox_type = determine_sandbox_type(executable_path, sandboxed_app_id)
        return (
            app_id,
            title,
            pid,
            executable_path,
            sandbox_type,
            monitor_id,
            monitor_connector,
        )
    except Exception:
        if dbus is not None:
            logger.debug("DBus extension unavailable (transient)", exc_info=True)
        return None, None, None, None, None, None, None


def get_visible_windows() -> list:
    """Return visible-window list or [] sentinel on any failure."""
    try:
        bus = _session_bus()
        proxy = bus.get_object(FOCUSED_BUS_NAME, FOCUSED_OBJECT_PATH)
        iface = dbus.Interface(proxy, FOCUSED_IFACE)
        data = json.loads(str(iface.GetVisibleWindows()))
        if not isinstance(data, list):
            return []
        return data
    except Exception:
        logger.debug("get_visible_windows failed", exc_info=True)
        return []


# === Subscriber (signal) path ===

class SignalWakeup:
    """Thread-safe wakeup flag set by D-Bus signal handlers.

    The main loop waits on :meth:`wait` with ``POLL_INTERVAL`` as timeout, so
    focus/lock/sleep signals cause an immediate iteration while the 2 s poll
    remains the fallback heartbeat when signals are unavailable.
    """

    def __init__(self) -> None:
        self._event = threading.Event()

    def notify(self, *args, **kwargs) -> None:
        self._event.set()

    def wait(self, timeout: float) -> bool:
        fired = self._event.wait(timeout)
        if fired:
            self._event.clear()
        return fired


def subscribe_focus_changed(wakeup: SignalWakeup) -> bool:
    """Subscribe to extension ``FocusChanged``; False when unavailable."""
    try:
        bus = _session_bus()
        bus.add_signal_receiver(
            wakeup.notify,
            signal_name="FocusChanged",
            dbus_interface=FOCUSED_IFACE,
        )
        logger.info("Subscribed to FocusChanged signals")
        return True
    except Exception:
        logger.warning("FocusChanged subscription unavailable; poll fallback active")
        return False


def subscribe_lock_sleep(
    wakeup: SignalWakeup,
    on_lock: callable | None = None,  # type: ignore[valid-type]
    on_sleep: callable | None = None,  # type: ignore[valid-type]
) -> dict:
    """Subscribe to ScreenSaver + login1 signals; returns what succeeded."""
    status = {"screensaver": False, "login1": False}
    if dbus is None:
        return status
    try:
        bus = _session_bus()

        def _active_changed(active: bool) -> None:
            wakeup.notify()
            if on_lock is not None:
                try:
                    on_lock(bool(active))
                except Exception:
                    logger.exception("on_lock handler failed")

        bus.add_signal_receiver(
            _active_changed,
            signal_name="ActiveChanged",
            dbus_interface="org.gnome.ScreenSaver",
        )
        status["screensaver"] = True
    except Exception:
        logger.debug("ScreenSaver signal subscription failed", exc_info=True)
    try:
        bus = _session_bus()

        def _prepare_for_sleep(sleeping: bool) -> None:
            wakeup.notify()
            if on_sleep is not None:
                try:
                    on_sleep(bool(sleeping))
                except Exception:
                    logger.exception("on_sleep handler failed")

        bus.add_signal_receiver(
            _prepare_for_sleep,
            signal_name="PrepareForSleep",
            dbus_interface="org.freedesktop.login1.Manager",
            path="/org/freedesktop/login1",
        )
        status["login1"] = True
    except Exception:
        logger.debug("login1 signal subscription failed", exc_info=True)
    if not any(status.values()):
        logger.warning("Lock/sleep signals unavailable; polling fallback active")
    return status


# === Session accounting (pure logic; D-Bus independent, unit-testable) ===

def normalize_monitor_id(raw) -> int | None:
    try:
        if raw is None:
            return None
        value = int(raw)
        return value if value >= 0 else None
    except (TypeError, ValueError):
        return None


def normalize_monitor_connector(raw) -> str | None:
    if raw is None:
        return None
    value = str(raw).strip()
    return value if value else None


def monitor_key(monitor_id: int | None, monitor_connector: str | None) -> str:
    if monitor_id is not None:
        return f"id:{monitor_id}"
    if monitor_connector:
        return f"conn:{monitor_connector}"
    return "unknown"


def build_session_data(
    app_id, app_name, start_time, pid, executable_path, sandbox_type,
    monitor_id, monitor_connector,
) -> dict:
    return {
        "app_id": app_id,
        "app_name": app_name,
        "start_time": int(start_time),
        "pid": pid,
        "executable_path": executable_path,
        "sandbox_type": sandbox_type,
        "monitor_id": monitor_id,
        "monitor_connector": monitor_connector,
    }


def close_session(conn, session: dict, now: int, reason: str) -> None:
    conn.execute(
        CLOSE_SESSION_SQL,
        (
            int(now),
            session["app_id"],
            session["start_time"],
            session["monitor_id"],
            session["monitor_id"],
            session["monitor_connector"],
            session["monitor_connector"],
        ),
    )
    conn.commit()
    logger.info(
        "Closed [%s]: %s (%s) duration %s s monitor=%s(%s)",
        reason,
        session["app_id"],
        session["app_name"],
        int(now) - int(session["start_time"]),
        session["monitor_connector"],
        session["monitor_id"],
    )


def insert_session(
    conn,
    app_id,
    app_name,
    pid,
    executable_path,
    sandbox_type,
    monitor_id,
    monitor_connector,
    now: int,
    username: str | None = None,
) -> dict:
    insert_window_session(
        conn,
        app_id,
        app_name,
        int(now),
        executable_path,
        sandbox_type,
        pid,
        username or CURRENT_USER,
        monitor_id,
        monitor_connector,
    )
    logger.info(
        "Started: %s (%s) [PID: %s, sandbox: %s, monitor: %s(%s)]",
        app_id,
        app_name,
        pid,
        sandbox_type,
        monitor_connector,
        monitor_id,
    )
    return build_session_data(
        app_id, app_name, now, pid, executable_path, sandbox_type,
        monitor_id, monitor_connector,
    )


def heartbeat_session(conn, session: dict, now: float) -> None:
    conn.execute(
        CLOSE_SESSION_SQL,
        (
            int(now),
            session["app_id"],
            session["start_time"],
            session["monitor_id"],
            session["monitor_id"],
            session["monitor_connector"],
            session["monitor_connector"],
        ),
    )


def close_all_sessions(conn, active_sessions: dict, reason: str, now: int | None = None) -> None:
    if not active_sessions:
        return
    ts = int(now if now is not None else time.time())
    for key in list(active_sessions.keys()):
        close_session(conn, active_sessions[key], ts, reason)
        del active_sessions[key]


class SessionCollector:
    """In-memory Active Session mirror: at most one session per Monitor Key."""

    def __init__(self, conn: sqlite3.Connection, username: str | None = None) -> None:
        self.conn = conn
        self.username = username or CURRENT_USER
        self.active_sessions: dict[str, dict] = {}
        self.screen_locked = False

    # -- poll iteration -------------------------------------------------
    def observe(
        self,
        app_id: str | None,
        app_name: str | None,
        pid,
        executable_path,
        sandbox_type,
        monitor_id,
        monitor_connector,
        now: int | None = None,
    ) -> None:
        """Account one poll sample for the focused window (or lack thereof)."""
        ts = int(now if now is not None else time.time())
        if app_id in IGNORE_APPS:
            app_id = None
            app_name = None
        if self.screen_locked:
            return
        if app_id:
            monitor_id = normalize_monitor_id(monitor_id)
            monitor_connector = normalize_monitor_connector(monitor_connector)
            key = monitor_key(monitor_id, monitor_connector)
            current = self.active_sessions.get(key)
            if current and current["app_id"] == app_id and current["app_name"] == app_name:
                current["pid"] = pid
                current["executable_path"] = executable_path
                current["sandbox_type"] = sandbox_type
            else:
                if current:
                    close_session(self.conn, current, ts, "same-monitor-focus-switch")
                self.active_sessions[key] = insert_session(
                    self.conn, app_id, app_name, pid, executable_path, sandbox_type,
                    monitor_id, monitor_connector, ts, self.username,
                )
        else:
            monitor_id = normalize_monitor_id(monitor_id)
            monitor_connector = normalize_monitor_connector(monitor_connector)
            key = monitor_key(monitor_id, monitor_connector)
            if key in self.active_sessions and (monitor_id is not None or monitor_connector):
                close_session(self.conn, self.active_sessions[key], ts, "focus-lost-on-monitor")
                del self.active_sessions[key]
            elif monitor_id is None and monitor_connector is None:
                close_all_sessions(self.conn, self.active_sessions, "focus-lost", ts)

    def on_lock_changed(self, locked: bool, now: int | None = None) -> None:
        ts = int(now if now is not None else time.time())
        if locked == self.screen_locked:
            return
        self.screen_locked = locked
        if locked:
            logger.info("Screen locked — pausing tracking (%d active)", len(self.active_sessions))
            close_all_sessions(self.conn, self.active_sessions, "screen-locked", ts)

    def on_sleep(self, sleeping: bool, now: int | None = None) -> None:
        """login1 PrepareForSleep: True closes all; False (resume) just wakes."""
        if sleeping:
            logger.warning("Sleep signal — closing sessions (suspend-resume)")
            close_all_sessions(
                self.conn, self.active_sessions, "suspend-resume",
                now if now is not None else time.time(),
            )

    def check_suspend_gap(
        self, last_loop_ts: float, now_ts: float, threshold: int
    ) -> bool:
        """Close stale sessions when the wall-clock gap implies suspend."""
        if now_ts - last_loop_ts > threshold:
            logger.warning(
                "Suspend gap %.1fs > %ds; closing stale sessions",
                now_ts - last_loop_ts, threshold,
            )
            close_all_sessions(
                self.conn, self.active_sessions, "suspend-resume", int(now_ts)
            )
            return True
        return False

    def reap_dead_pids(self, focused_key: str | None, now: int | None = None) -> None:
        if len(self.active_sessions) <= 1:
            return
        ts = int(now if now is not None else time.time())
        dead = [
            k for k, s in self.active_sessions.items()
            if k != focused_key and not is_pid_alive(s.get("pid"))
        ]
        for k in dead:
            close_session(self.conn, self.active_sessions[k], ts, "pid-dead")
            del self.active_sessions[k]

    def heartbeat(self, now: float) -> None:
        for session in self.active_sessions.values():
            heartbeat_session(self.conn, session, now)
        self.conn.commit()


def recover_visible_sessions(conn, active_sessions: dict, username: str | None = None) -> None:
    """Reconcile memory + DB against the extension visible-windows snapshot."""
    windows = get_visible_windows()
    if not windows:
        logger.info("Recovery: no visible windows returned")
        return
    now = int(time.time())
    user = username or CURRENT_USER
    visible_by_monitor: dict[str, dict] = {}
    for item in windows:
        app_id = str(item.get("app_id", "") or "").strip()
        if app_id in IGNORE_APPS:
            continue
        monitor_id = normalize_monitor_id(item.get("monitor_index"))
        monitor_connector = normalize_monitor_connector(item.get("monitor_connector"))
        key = monitor_key(monitor_id, monitor_connector)
        current_item = visible_by_monitor.get(key)
        if current_item is None or bool(item.get("focused", False)):
            visible_by_monitor[key] = item
    inserted = resumed = closed = 0
    for key in list(active_sessions.keys()):
        if key not in visible_by_monitor:
            close_session(conn, active_sessions[key], now, "recovery-not-visible")
            del active_sessions[key]
            closed += 1
    for key, item in visible_by_monitor.items():
        app_id = str(item.get("app_id", "") or "").strip()
        app_name = str(item.get("title", "") or "")
        pid = item.get("pid")
        sandboxed_app_id = item.get("sandboxed_app_id")
        monitor_id = normalize_monitor_id(item.get("monitor_index"))
        monitor_connector = normalize_monitor_connector(item.get("monitor_connector"))
        executable_path = get_executable_path(pid) if pid else None
        sandbox_type = determine_sandbox_type(executable_path, sandboxed_app_id)
        current = active_sessions.get(key)
        if current and current["app_id"] == app_id and current["app_name"] == app_name:
            resumed += 1
            continue
        if current:
            close_session(conn, current, now, "recovery-window-changed")
            closed += 1
        active_sessions[key] = insert_session(
            conn, app_id, app_name, pid, executable_path, sandbox_type,
            monitor_id, monitor_connector, now, user,
        )
        inserted += 1
    logger.info(
        "Recovery summary: visible=%s active=%s inserted=%s resumed=%s closed=%s",
        len(visible_by_monitor), len(active_sessions), inserted, resumed, closed,
    )


# === CLI / main loop ===

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TimeCraft Wayland session collector")
    parser.add_argument("--dev", action="store_true",
                        help="temp-DB mode: isolated DB in $TMPDIR, stderr logs")
    parser.add_argument("--db-path", default=None)
    parser.add_argument("--log-path", default=None)
    parser.add_argument("--poll-interval", type=int, default=None)
    parser.add_argument("--heartbeat-interval", type=int, default=None)
    parser.add_argument("--no-wait", action="store_true",
                        help="skip waiting for the D-Bus service at startup")
    parser.add_argument("--no-subscribe", action="store_true",
                        help="disable signal subscription (poll only)")
    return parser.parse_args(argv)


def setup_logging(log_path: str | None, dev_mode: bool) -> None:
    if dev_mode or not log_path:
        logging.basicConfig(
            level=logging.DEBUG if dev_mode else logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
            stream=sys.stderr,
        )
    else:
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
        logging.basicConfig(
            filename=log_path,
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
        )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dev_dir = None
    if args.dev:
        dev_dir = tempfile.mkdtemp(prefix="timecraft-tracker-dev-")
        db_path = os.path.join(dev_dir, "usage.db")
        log_path = None
        poll_interval = args.poll_interval or 2
        heartbeat_interval = args.heartbeat_interval if args.heartbeat_interval is not None else 0
        no_wait = True
    else:
        db_path = args.db_path or DB_PATH
        log_path = args.log_path or LOG_FILE
        poll_interval = args.poll_interval or POLL_INTERVAL
        heartbeat_interval = (
            args.heartbeat_interval if args.heartbeat_interval is not None
            else HEARTBEAT_INTERVAL
        )
        no_wait = args.no_wait
    suspend_threshold = max(poll_interval * 5, 30)

    setup_logging(log_path, args.dev)
    logger.info("=== TimeCraft tracker starting (dev=%s, db=%s) ===", args.dev, db_path)
    init_db(db_path)
    conn = open_db(db_path)
    collector = SessionCollector(conn)

    stop = threading.Event()
    wakeup = SignalWakeup()

    def _handle_stop(signum, frame):
        logger.info("Signal %s received; shutting down", signum)
        stop.set()
        wakeup.notify()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handle_stop)
        except (OSError, ValueError):
            pass

    if not no_wait and not wait_for_dbus_service():
        logger.error("Exiting: D-Bus service unavailable")
        return 1

    if not args.no_subscribe and dbus is not None:
        subscribe_focus_changed(wakeup)
        subscribe_lock_sleep(
            wakeup,
            on_lock=lambda locked: collector.on_lock_changed(locked),
            on_sleep=lambda sleeping: collector.on_sleep(sleeping),
        )

    recover_visible_sessions(conn, collector.active_sessions)
    last_heartbeat = time.time()
    last_loop_ts = time.time()
    logger.info(
        "Entering main loop (poll: %d s, heartbeat: %d s, suspend-threshold: %d s)",
        poll_interval, heartbeat_interval, suspend_threshold,
    )
    try:
        while not stop.is_set():
            now_ts = time.time()
            if collector.check_suspend_gap(last_loop_ts, now_ts, suspend_threshold):
                if not is_screen_locked():
                    recover_visible_sessions(conn, collector.active_sessions)
                last_heartbeat = now_ts
            last_loop_ts = now_ts

            locked_now = is_screen_locked()
            if locked_now != collector.screen_locked:
                collector.on_lock_changed(locked_now)
                if not locked_now:
                    recover_visible_sessions(conn, collector.active_sessions)

            if not collector.screen_locked:
                try:
                    sample = get_current_active_window()
                except Exception:
                    logger.exception("Error in polling loop (inner)")
                    sample = (None,) * 7
                app_id, app_name, pid, exe, sandbox, mon_id, mon_conn = sample
                now = int(time.time())
                collector.observe(
                    app_id, app_name, pid, exe, sandbox, mon_id, mon_conn, now
                )
                if len(collector.active_sessions) > 1 and app_id:
                    collector.reap_dead_pids(
                        monitor_key(
                            normalize_monitor_id(mon_id),
                            normalize_monitor_connector(mon_conn),
                        ),
                        now,
                    )

            if heartbeat_interval > 0 and collector.active_sessions:
                now = time.time()
                if now - last_heartbeat >= heartbeat_interval:
                    collector.heartbeat(now)
                    last_heartbeat = now

            if stop.is_set():
                break
            wakeup.wait(poll_interval)
    except KeyboardInterrupt:
        logger.info("Termination signal received")
    except Exception:
        logger.exception("Fatal error in main loop")
        raise
    finally:
        close_all_sessions(conn, collector.active_sessions, "shutdown")
        conn.close()
        logger.info("Tracker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())

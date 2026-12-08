#!/usr/bin/env python3
"""TimeCraft Wayland session collector daemon (unprivileged).

Usage Capture context: polls the GNOME Shell ``focused-window-dbus@local``
extension over D-Bus, maintains one active :term:`Usage Session` per
:term:`Monitor Key`, and persists raw sessions into ``usage.db`` (WAL).

Tag derivation lives downstream (Tag Processing context) and is
deliberately *not* performed here — ``usage_log`` is the contract.

Features:

* D-Bus ``FocusChanged`` subscriber with ``--poll-interval`` (default 2 s)
  poll-fallback heartbeat via :class:`SignalWakeup`.
* Active/inactive multi-monitor accounting keyed by :func:`monitor_key`.
* Lock handling via ``org.gnome.ScreenSaver`` / ``org.freedesktop.ScreenSaver``
  ``ActiveChanged`` + polling fallback, corroborated by the login1
  ``LockedHint`` property (system bus, written before the shield reports
  active), plus a WARNING when the extension's bus name vanishes while every
  lock probe still answers "unlocked"; sleep handling via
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

# ``storage.py`` sits beside this file; spec-loaded contexts (tests, the
# D-Bus mock runner) may not have this directory on ``sys.path``, and
# every context must resolve the *same* canonical module — a test that
# patches ``storage`` must reach the collector's writes.
_STORAGE_DIR = os.path.dirname(os.path.abspath(__file__))
if _STORAGE_DIR not in sys.path:
    sys.path.insert(0, _STORAGE_DIR)

from storage import IpcStore, SOCKET_PATH, SqliteStore, is_ipc

try:
    import dbus
    from dbus.mainloop.glib import DBusGMainLoop
except Exception:  # pragma: no cover - headless CI has no dbus mainloop
    dbus = None  # type: ignore[assignment]
    DBusGMainLoop = None  # type: ignore[assignment]

# GLib is loaded lazily: poll-only runs (headless CI, --no-subscribe) must not
# pay its RSS cost, and the import order keeps ``import tracker`` working in
# environments without PyGObject.
GLib = None  # type: ignore[assignment]
_GLIB_STATE = "untried"  # untried | loaded | missing


def load_glib():
    """Import GLib once; returns the module or None (poll-only fallback)."""
    global GLib, _GLIB_STATE
    if _GLIB_STATE == "untried":
        try:
            from gi.repository import GLib as _glib
        except Exception:  # pragma: no cover - no PyGObject installed
            _GLIB_STATE = "missing"
        else:
            GLib = _glib
            _GLIB_STATE = "loaded"
    return GLib


import json

# === Configuration ===

DEFAULT_DB_PATH = "~/.local/share/timecraft-tracker/usage.db"
DEFAULT_LOG_PATH = "~/.local/share/timecraft-tracker/tracker.log"


def get_env_path(var: str, default: str) -> str:
    path = os.environ.get(var, default)
    if path.startswith("~/"):
        path = os.path.expanduser(path)
    return path


def get_env_float(var: str, default: float, minimum: float = 0.0) -> float:
    """Read a float env var; unusable values fall back to the default."""
    raw = os.environ.get(var)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def now_ms() -> int:
    """Wall-clock **milliseconds** — the unit of ``focus_events.focus_time``.

    Sub-second focus switches only survive if the timestamp can express
    them: two switches inside one second currently produce 0 s segments
    downstream. ``usage_log.start_time``/``last_seen`` deliberately stay in
    seconds (session lifetime, read by dashboards), so collector ``now``
    arguments are milliseconds and are narrowed with ``// 1000`` where they
    reach a usage_log column.
    """
    return time.time_ns() // 1_000_000


DB_PATH = get_env_path("TRACKER_DB_PATH", DEFAULT_DB_PATH)
LOG_FILE = get_env_path("TRACKER_LOG_PATH", DEFAULT_LOG_PATH)
POLL_INTERVAL = get_env_float("TRACKER_POLL_INTERVAL", 2.0, minimum=0.001)
HEARTBEAT_INTERVAL = int(os.environ.get("TRACKER_HEARTBEAT_INTERVAL", "10"))
SUSPEND_GAP_THRESHOLD = int(get_env_float(
    "TRACKER_SUSPEND_GAP_THRESHOLD", max(POLL_INTERVAL * 5, 30)
))
DBUS_SERVICE_WAIT = int(os.environ.get("TRACKER_DBUS_WAIT", "30"))
# dbus-python defaults to 25 s per blocking call; three calls per iteration
# made one stalled service cost minutes of focus coverage.
DBUS_CALL_TIMEOUT = get_env_float("TRACKER_DBUS_CALL_TIMEOUT", 2.0, minimum=0.1)
# Lock-state caching: how long a probe result stays fresh, and how long a
# service that errored is skipped before it is tried again.
LOCK_CACHE_TTL = get_env_float("TRACKER_LOCK_TTL", 1.0, minimum=0.0)
LOCK_PROBE_TTL = get_env_float("TRACKER_LOCK_PROBE_TTL", 60.0, minimum=0.0)
# How long a login1/ScreenSaver lock disagreement is believed. The hint can
# legitimately lead GetActive by about a second (gnome-shell writes it in
# _setLocked() before the shield reports active), so a short disagreement is
# the lock we want to catch; one lasting this long is a stale hint left by a
# shell that died mid-lock, and believing it would freeze focus accounting.
HINT_DISAGREE_TTL = get_env_float("TRACKER_LOCK_HINT_TTL", 60.0, minimum=0.0)
# Optional lock-state simulation for tests: a JSON file holding
# {"locked": bool, "locked_hint": bool}. When set, probe_screen_lock takes
# its ScreenSaver vote and its login1 vote from that file instead of the
# buses, so a running daemon can be locked and unlocked without any desktop
# session — corroboration, the disagreement TTL and the cache below all run
# unchanged on top of the simulated votes.
LOCK_SIM_PATH = os.environ.get("TRACKER_LOCK_SIM", "")
# last_seen freshness: the heartbeat is the authority, observe() only nudges
# it — one write per interval instead of one per poll iteration.
TOUCH_INTERVAL = get_env_float("TRACKER_TOUCH_INTERVAL", 5.0, minimum=0.0)
# How often the sampling counters are summarised (DEBUG): this is the number
# to watch when wondering whether fast switches are being dropped.
STATS_LOG_INTERVAL = get_env_float("TRACKER_STATS_LOG_INTERVAL", 30.0, minimum=1.0)
# Seconds a silent extension may keep its streams open before they are
# bounded: short D-Bus blips must not fragment a focus segment, sustained
# outages must not bill the previous app for time nobody measured.
OUTAGE_GRACE = get_env_float("TRACKER_OUTAGE_GRACE", 5.0, minimum=0.0)
# Dead instances must be reaped on their own cadence: it used to piggyback
# on the heartbeat, so TRACKER_HEARTBEAT_INTERVAL=0 (the shipped unit)
# stopped reaping entirely and a dead app kept accruing runtime until the
# next unlock/resume snapshot.
REAP_INTERVAL = get_env_float("TRACKER_REAP_INTERVAL", 30.0, minimum=1.0)
# Windows that open mid-session and are never focused were only discovered
# at startup/unlock/resume, so they had no `usage_log` row at all and their
# time was never counted. Re-enumerate on a slow cadence (0 disables).
SNAPSHOT_INTERVAL = get_env_float("TRACKER_SNAPSHOT_INTERVAL", 60.0, minimum=0.0)

try:
    CURRENT_USER = pwd.getpwuid(os.getuid()).pw_name
except Exception:
    CURRENT_USER = os.environ.get("USER", "unknown")

# Apps never logged.
IGNORE_APPS = {"", "gnome-shell", "gjs", "org.gnome.Shell"}

FOCUSED_BUS_NAME = "org.gnome.Shell.Extensions.FocusedWindow"
FOCUSED_OBJECT_PATH = "/org/gnome/Shell/Extensions/FocusedWindow"
FOCUSED_IFACE = "org.gnome.Shell.Extensions.FocusedWindow"

logger = logging.getLogger("timecraft-tracker")

# Prepared statements for the fresh model (no migrations; old DBs are discarded).
# ``usage_log`` holds one row per process instance (runtime clock);
# ``focus_events`` holds one append-only row per focus change or gap marker
# (attention clock). Focus duration is derived, never stored.
INSERT_INSTANCE_SQL = """
INSERT INTO usage_log
(app_id, app_name, start_time, last_seen, executable_path, sandbox_type,
 pid, proc_start_time, username, is_closed)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
"""

TOUCH_INSTANCE_SQL = """
UPDATE usage_log
SET last_seen = ?
WHERE id = ? AND is_closed = 0
"""

CLOSE_INSTANCE_SQL = """
UPDATE usage_log
SET last_seen = ?, is_closed = 1
WHERE id = ? AND is_closed = 0
"""

APPEND_FOCUS_EVENT_SQL = """
INSERT INTO focus_events
(usage_log_id, app_name, window_id, monitor_id, monitor_connector, monitor_key,
 kind, focus_time)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
"""

# Event kinds. Only segments starting at KIND_FOCUS count toward attention.
KIND_FOCUS = "focus"
KIND_UNFOCUSED = "unfocused"
KIND_LOCKED = "locked"
KIND_UNLOCKED = "unlocked"
KIND_SUSPENDED = "suspended"
KIND_RESUMED = "resumed"
KIND_SHUTDOWN = "shutdown"
KIND_RECOVERY = "recovery"

COUNTABLE_END_KINDS = frozenset(
    {KIND_FOCUS, KIND_UNFOCUSED, KIND_LOCKED, KIND_SUSPENDED, KIND_SHUTDOWN}
)

GLOBAL_MONITOR_KEY = "global"


# === File permissions ===

OWNER_ONLY_DIR_MODE = 0o700
OWNER_ONLY_FILE_MODE = 0o600


def ensure_private_dir(path: str) -> None:
    """Create ``path`` (and missing parents) with mode 0700.

    Existing directories are left untouched: the collector never decides
    the mode of a directory it did not create.
    """
    os.makedirs(path, mode=OWNER_ONLY_DIR_MODE, exist_ok=True)


def tighten_private_file(path: str) -> None:
    """Tighten an existing regular file to 0600.

    Symlinks, devices, and FIFOs are a no-op — ``--log-path /dev/stderr``
    must keep working, and chmod must never follow a link.
    """
    if os.path.isfile(path) and not os.path.islink(path):
        os.chmod(path, OWNER_ONLY_FILE_MODE)


def ensure_private_file(path: str) -> None:
    """Create ``path`` with mode 0600 without truncating existing content.

    A pre-existing regular file is tightened to 0600 as well, so databases
    written before owner-only creation lose their world-readable window
    on the next start.
    """
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, OWNER_ONLY_FILE_MODE)
    except FileExistsError:
        tighten_private_file(path)
    else:
        os.close(fd)
        # Normalise to exactly 0600 — a pathological umask can strip bits
        # off the creation mode as well.
        os.chmod(path, OWNER_ONLY_FILE_MODE)


# === Database ===

def init_db(db_path: str | None = None) -> None:
    """Create the fresh schema idempotently with WAL pragmas.

    No migrations: databases written by the old focus-duration model are
    discarded on switch-over; a fresh ``usage.db`` starts here.
    """
    path = db_path or DB_PATH
    ensure_private_dir(os.path.dirname(os.path.abspath(path)))
    conn = open_db(path)
    try:
        legacy = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
            " AND name = 'usage_log'"
        ).fetchone()[0]
        if legacy:
            cols = {
                row[1] for row in conn.execute("PRAGMA table_info(usage_log)")
            }
            if "last_seen" not in cols or "is_closed" not in cols:
                conn.close()
                backup = f"{path}.bak.{int(time.time())}"
                os.replace(path, backup)
                for sidecar in (f"{path}-wal", f"{path}-shm"):
                    try:
                        os.remove(sidecar)
                    except OSError:
                        pass
                logger.warning(
                    "Legacy usage.db schema found; moved to %s and starting fresh",
                    backup,
                )
                conn = open_db(path)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                app_id TEXT NOT NULL,
                app_name TEXT,
                start_time INTEGER NOT NULL,
                last_seen INTEGER NOT NULL,
                executable_path TEXT,
                sandbox_type TEXT DEFAULT 'unknown',
                pid INTEGER,
                proc_start_time INTEGER NOT NULL DEFAULT 0,
                username TEXT,
                is_closed INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS focus_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usage_log_id INTEGER REFERENCES usage_log(id) ON DELETE CASCADE,
                app_name TEXT,
                window_id INTEGER,
                monitor_id INTEGER,
                monitor_connector TEXT,
                monitor_key TEXT NOT NULL,
                kind TEXT NOT NULL,
                focus_time INTEGER NOT NULL
            )
            """
        )
        try:
            # Fresh-model databases created before per-window focus splitting.
            conn.execute("ALTER TABLE focus_events ADD COLUMN window_id INTEGER")
        except sqlite3.OperationalError:
            pass  # column already exists
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_start ON usage_log(start_time)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_open_identity"
            " ON usage_log(pid, proc_start_time) WHERE is_closed = 0"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_open_inst"
            " ON usage_log(is_closed, pid)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_focus_stream"
            " ON focus_events(monitor_key, focus_time, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_focus_log"
            " ON focus_events(usage_log_id, focus_time)"
        )
        # Partial day-range index: the desktop/daemon analytics scans filter
        # `kind='focus' AND monitor_key != 'global'` over a focus_time range,
        # which idx_focus_stream's leading `monitor_key !=` cannot serve —
        # each such query full-scanned focus_events (seconds on a long-lived
        # store). Matches src-tauri/sql/usage_log_ddl.sql; IF NOT EXISTS
        # upgrades databases created before it on the next start.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_focus_day"
            " ON focus_events(focus_time, id)"
            " WHERE kind = 'focus' AND monitor_key != 'global'"
        )
        conn.commit()
    finally:
        conn.close()


def open_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open ``usage.db`` owner-only with WAL + busy_timeout for multi-process safety."""
    path = db_path or DB_PATH
    ensure_private_file(path)
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")
    # WAL sidecars inherit the creating process's umask; tighten them here
    # so a non-unit run cannot leave a readable journal beside the database.
    tighten_private_file(f"{path}-wal")
    tighten_private_file(f"{path}-shm")
    return conn


def insert_instance(
    conn: sqlite3.Connection,
    app_id: str,
    app_name: str | None,
    start_time: int,
    executable_path: str | None,
    sandbox_type: str | None,
    pid: int | None,
    proc_start_time: int,
    username: str,
) -> int:
    """Insert one application instance (runtime clock); return row id.

    ``start_time`` and ``last_seen`` are **epoch seconds** (session clock,
    unlike the millisecond ``focus_events.focus_time``); they are initialized
    equal and ``last_seen`` advances only on positive liveness proof. Old DBs
    are not migrated.
    """
    cur = conn.execute(
        INSERT_INSTANCE_SQL,
        (
            app_id,
            app_name,
            int(start_time),
            int(start_time),
            executable_path,
            sandbox_type or "unknown",
            pid,
            int(proc_start_time),
            username,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


# Backward-compatible alias for the old single-table writer name.
def insert_window_session(
    conn: sqlite3.Connection,
    app_id: str,
    app_name: str | None,
    start_time: int,
    executable_path: str | None,
    sandbox_type: str | None,
    pid: int | None,
    username: str,
    monitor_id: int | None = None,
    monitor_connector: str | None = None,
    proc_start_time: int = 0,
) -> int:
    """Legacy-named wrapper; inserts an instance (monitor args are ignored)."""
    return insert_instance(
        conn, app_id, app_name, start_time, executable_path, sandbox_type,
        pid, proc_start_time, username,
    )


def append_focus_event(
    conn: sqlite3.Connection,
    usage_log_id: int | None,
    app_name: str | None,
    monitor_id: int | None,
    monitor_connector: str | None,
    monitor_key: str,
    kind: str,
    focus_time: int,
    window_id: int | None = None,
) -> int:
    """Append one focus/gap event (attention clock); return row id.

    ``focus_time`` is **epoch milliseconds** (see :func:`now_ms`): sub-second
    switches are only representable if the column can express them, and the
    same-second case used to derive 0 s segments downstream.

    Writers only append; durations are derived by readers. Gap markers pass
    ``usage_log_id=None`` and ``app_name=None`` and are never tagged.
    ``window_id`` splits focus between same-title windows of one process.
    """
    cur = conn.execute(
        APPEND_FOCUS_EVENT_SQL,
        (
            usage_log_id,
            app_name,
            window_id,
            monitor_id,
            monitor_connector,
            monitor_key,
            kind,
            int(focus_time),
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


def get_proc_start_time(pid: int | None) -> int:
    """Kernel process starttime (``/proc/<pid>/stat`` field 22) for identity.

    Paired with the numeric pid it survives pid recycling: a reused pid gets
    a different starttime and therefore a different instance. Returns 0 when
    the process cannot be inspected.
    """
    try:
        if not pid:
            return 0
        with open(f"/proc/{pid}/stat", "r") as handle:
            fields = handle.read().rsplit(")", 1)[-1].split()
        # Fields after comm start at field 3 (state); starttime is field 22,
        # i.e. index 19. (Index 20 is vsize, which changes as the process
        # allocates — using it would fork a new instance on every poll.)
        return int(fields[19])
    except (OSError, ValueError, IndexError):
        return 0


def is_pid_alive(
    pid: int | None,
    expected_exe: str | None = None,
    expected_start: int = 0,
) -> bool:
    """True only on positive identity proof; unknown pids never count alive."""
    if not pid or pid <= 0:
        return False
    if not os.path.exists(f"/proc/{pid}"):
        return False
    if expected_exe:
        if get_executable_path(pid) != expected_exe:
            return False
    if expected_start:
        if get_proc_start_time(pid) != expected_start:
            return False
    return True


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
    # Executable resolution failed: unknown, never native. A row with an
    # empty path and "native" would mislabel a read failure as native.
    return "unknown"


# === D-Bus access (poll path; each failure returns a sentinel, never raises) ===

def _iface_call(func, *args, timeout: float = DBUS_CALL_TIMEOUT):
    """Invoke a D-Bus proxy method with a bounded timeout.

    dbus-python waits up to 25 s by default. Test doubles that take no
    keyword arguments fall back to the plain call.
    """
    try:
        return func(*args, timeout=timeout)
    except TypeError:
        return func(*args)


def _session_bus():  # pragma: no cover - requires live session bus
    if dbus is None:
        raise RuntimeError("dbus module unavailable")
    if DBusGMainLoop is not None:
        try:
            DBusGMainLoop(set_as_default=True)
        except Exception:
            pass
    return dbus.SessionBus()


def _system_bus():  # pragma: no cover - requires live system bus
    """logind lives on the *system* bus; the session bus cannot reach it."""
    if dbus is None:
        raise RuntimeError("dbus module unavailable")
    return dbus.SystemBus()


def wait_for_dbus_service(
    timeout: int = DBUS_SERVICE_WAIT, stop: "callable | None" = None  # type: ignore[valid-type]
) -> bool:
    """Wait for the extension to answer; ``stop()`` aborts the wait early.

    Without ``stop``, a Ctrl-C during startup still waited out the full
    timeout because the wait loop never observed the stop flag.
    """
    start = time.time()
    while time.time() - start < timeout:
        if stop is not None and stop():
            logger.debug("Startup wait aborted by stop request")
            return False
        try:
            bus = _session_bus()
            proxy = bus.get_object(FOCUSED_BUS_NAME, FOCUSED_OBJECT_PATH)
            iface = dbus.Interface(proxy, FOCUSED_IFACE)
            json.loads(str(_iface_call(iface.Get)))
            logger.info("D-Bus service found and responding")
            return True
        except Exception as e:
            logger.debug("Waiting for D-Bus service: %s", e)
            time.sleep(2)
    logger.error("D-Bus service not available after %d seconds", timeout)
    return False


LOCK_SERVICES = (
    ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver"),
    (
        "org.freedesktop.ScreenSaver",
        "/org/freedesktop/ScreenSaver",
        "org.freedesktop.ScreenSaver",
    ),
)

# login1 is the independent lock vote: a *property* on the system bus, written
# by gnome-shell in ScreenShield._setLocked() — which runs before the shield
# reports active — so LockedHint can lead GetActive by about a second.
LOGIN1_BUS = "org.freedesktop.login1"
LOGIN1_SERVICE = "org.freedesktop.login1.Session"
LOGIN1_MANAGER_PATH = "/org/freedesktop/login1"
LOGIN1_MANAGER_IFACE = "org.freedesktop.login1.Manager"
LOGIN1_SEAT_PATH = "/org/freedesktop/login1/seat/seat0"
LOGIN1_SEAT_IFACE = "org.freedesktop.login1.Seat"
PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"

# Session path resolved once per process. ``""`` plus a backoff timestamp
# means "this process is in no login session": stop asking every poll.
_LOGIN1_PATH = ""
_LOGIN1_UNTIL = 0.0
_HINT_SINCE: float | None = None  # when GetActive and the hint first disagreed
_HINT_DEMOTED = False              # sustained disagreement: stop trusting it


def _login1_session_path(bus) -> str | None:
    """Object path of the session whose ``LockedHint`` we read.

    ``GetSessionByPID`` is exact but only answers for a process inside a login
    session — the tracker normally runs as a systemd *user* service, which is
    not — so the fallbacks walk outward: every session of our uid (preferring
    one attached to a seat, i.e. the graphical session), then the seat's
    active session. Resolved once; a miss is retried after ``LOCK_PROBE_TTL``
    instead of on every poll.
    """
    global _LOGIN1_PATH, _LOGIN1_UNTIL
    if _LOGIN1_PATH:
        return _LOGIN1_PATH
    now = time.monotonic()
    if now < _LOGIN1_UNTIL:
        return None

    try:
        mgr = dbus.Interface(
            bus.get_object(LOGIN1_BUS, LOGIN1_MANAGER_PATH), LOGIN1_MANAGER_IFACE
        )
    except Exception:
        mgr = None

    path = ""
    if mgr is not None:
        try:
            path = str(_iface_call(mgr.GetSessionByPID, os.getpid()))
        except Exception:
            path = ""
        if not path:
            try:
                best = ""
                for entry in _iface_call(mgr.ListSessions) or ():
                    # a(susso): session id, uid, user name, seat id, path
                    if int(entry[1]) != os.getuid():
                        continue
                    best = best or str(entry[4])
                    if str(entry[3]):  # seat-attached -> the graphical session
                        path = str(entry[4])
                        break
                path = path or best
            except Exception:
                path = ""

    if not path:
        try:
            seat = dbus.Interface(
                bus.get_object(LOGIN1_BUS, LOGIN1_SEAT_PATH), LOGIN1_SEAT_IFACE
            )
            props = dbus.Interface(seat, PROPERTIES_IFACE)
            active = _iface_call(props.Get, LOGIN1_SEAT_IFACE, "ActiveSession")
            path = str(active[1]) if active else ""
            if path and not path.startswith("/"):
                path = ""
        except Exception:
            path = ""

    if path:
        _LOGIN1_PATH = path
        logger.debug("login1 session resolved: %s", path)
        return path

    _LOGIN1_UNTIL = now + LOCK_PROBE_TTL
    logger.debug(
        "login1 session not found (process outside a login session); "
        "LockedHint unavailable for %.0fs",
        LOCK_PROBE_TTL,
    )
    return None


def _locked_hint() -> tuple[bool | None, bool]:
    """``(LockedHint, readable)`` from logind — the independent lock vote.

    ``(None, False)`` means *no vote*: no system bus, no login session for
    this process, or a property that failed to read. The vote is asymmetric on
    purpose — a ``True`` can establish a lock the shield has not registered
    yet, but a ``False`` never overturns a ScreenSaver answer, because an
    account without a password never gets a hint written at all.
    """
    if dbus is None:
        return None, False
    try:
        bus = _system_bus()
        path = _login1_session_path(bus)
        if not path:
            return None, False
        props = dbus.Interface(bus.get_object(LOGIN1_BUS, path), PROPERTIES_IFACE)
        value = _iface_call(props.Get, LOGIN1_SERVICE, "LockedHint")
        return bool(value), True
    except Exception as e:
        logger.debug("is_screen_locked: service=%s unavailable: %s", LOGIN1_SERVICE, e)
        return None, False


def _reset_hint_disagreement() -> None:
    global _HINT_SINCE, _HINT_DEMOTED
    _HINT_SINCE = None
    _HINT_DEMOTED = False


def _hint_vote(active: bool | None, hint: bool | None) -> bool:
    """Merge the login1 vote into the ScreenSaver answer.

    A hint saying "locked" while a live ``GetActive()`` says "unlocked" is
    either the unregistered lock this vote exists to catch (observed: the hint
    flips about a second before the shield) or a stale hint left behind by a
    shell that died mid-lock. The first ``HINT_DISAGREE_TTL`` seconds are
    believed; after that the hint is demoted until the two sources agree
    again, because a permanently "locked" hint would stop focus sampling for
    the rest of the session.
    """
    global _HINT_SINCE, _HINT_DEMOTED
    if not hint or active is not False:
        _reset_hint_disagreement()
        return bool(hint)
    now = time.monotonic()
    if _HINT_SINCE is None:
        _HINT_SINCE = now
    if now - _HINT_SINCE < HINT_DISAGREE_TTL:
        return True
    if not _HINT_DEMOTED:
        _HINT_DEMOTED = True
        logger.warning(
            "login1 LockedHint still reports locked %.0fs after GetActive() "
            "started reporting unlocked; trusting GetActive from now on "
            "(stale hint?)",
            now - _HINT_SINCE,
        )
    return False


def _lock_sim_votes() -> tuple[bool, bool] | None:
    """``(GetActive, LockedHint)`` votes from the ``TRACKER_LOCK_SIM`` file.

    Returns ``None`` when simulation is off or the file is unreadable or
    malformed: a broken simulation degrades to the real probes instead of
    freezing lock state, and the debug log says why. The two votes stay
    separate on purpose — the hint can lead GetActive (see
    :func:`_hint_vote`), so a simulation must be able to express that
    transition too.
    """
    if not LOCK_SIM_PATH:
        return None
    try:
        with open(LOCK_SIM_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
        return bool(data["locked"]), bool(data["locked_hint"])
    except Exception as exc:  # unreadable, not JSON, key missing
        logger.debug("lock simulation unreadable (%s): %s", LOCK_SIM_PATH, exc)
        return None


def probe_screen_lock(
    preferred: str | None = None, skip: "set[str] | None" = None  # type: ignore[valid-type]
) -> tuple[bool, str | None, list[str]]:
    """Poll lock state: ScreenSaver ``GetActive``, corroborated by login1.

    Returns ``(locked, answering service, services that errored)``. An unknown
    service still means unlocked (sentinel False); ``preferred`` is tried
    first so a known-good answer costs one round-trip instead of two, and
    ``skip`` lets the caller drop services that just failed.

    ``GetActive() is True`` ends the probe after a single round-trip.
    Otherwise the login1 ``LockedHint`` property gets an independent vote
    (see :func:`_hint_vote`): its ``True`` promotes an unregistered lock,
    its ``False`` merely fails to corroborate and changes nothing.

    With ``TRACKER_LOCK_SIM`` set, both votes come from that file instead
    of the buses (see :func:`_lock_sim_votes`); everything after the votes
    — the merge, the sentinels, the error bookkeeping — is shared with the
    live path.
    """
    sim_votes = _lock_sim_votes()
    if sim_votes is None and dbus is None:
        return False, None, []
    services = LOCK_SERVICES
    if preferred:
        services = tuple(s for s in services if s[0] == preferred) + tuple(
            s for s in services if s[0] != preferred
        )
    failed: list[str] = []
    active: bool | None = None
    answering: str | None = None
    if sim_votes is not None:
        # The simulated ScreenSaver answers under its real name, so the
        # cache's sticky service preference means the same thing in a
        # simulated run as in a live one.
        active = sim_votes[0]
        answering = LOCK_SERVICES[0][0]
        logger.debug("is_screen_locked: simulation GetActive()=%s", active)
    else:
        for service, path, iface_name in services:
            if skip and service in skip:
                logger.debug(
                    "is_screen_locked: service=%s skipped (recent failure)", service
                )
                continue
            try:
                bus = _session_bus()
                proxy = bus.get_object(service, path)
                active = bool(_iface_call(dbus.Interface(proxy, iface_name).GetActive))
                answering = service
                logger.debug("is_screen_locked: service=%s GetActive()=%s", service, active)
                break
            except Exception as e:
                logger.debug("is_screen_locked: service=%s unavailable: %s", service, e)
                failed.append(service)

    if active:
        _reset_hint_disagreement()  # both sources agree on "locked"
        return True, answering, failed

    hint: bool | None = None
    hint_ok = False
    hint_skipped = bool(skip and LOGIN1_SERVICE in skip)
    if sim_votes is not None:
        hint, hint_ok = sim_votes[1], True
    elif not hint_skipped:
        hint, hint_ok = _locked_hint()
        if not hint_ok:
            # Unreadable here (no login session / system bus) is a real miss:
            # mark it unhealthy so the cache backs off instead of re-asking.
            failed.append(LOGIN1_SERVICE)

    if _hint_vote(active, hint):
        logger.debug(
            "is_screen_locked: login1 LockedHint corroborates lock (GetActive=%s)",
            active,
        )
        return True, answering or LOGIN1_SERVICE, failed
    return False, answering or (LOGIN1_SERVICE if hint_ok else None), failed


def is_screen_locked() -> bool:
    """Poll lock state; unknown sources mean unlocked (sentinel False)."""
    return probe_screen_lock()[0]


class ScreenLockCache:
    """TTL + sticky service preference so the hot loop stops re-probing.

    One ``is_screen_locked()`` call costs up to two blocking round-trips, one
    of them to a service that may never answer. The cache keeps the last
    result for ``ttl`` seconds, skips services that just errored for
    ``unhealthy_ttl`` seconds, and — when nothing answers at all — stops
    asking for ``unhealthy_ttl`` instead of once per poll.
    """

    def __init__(
        self,
        ttl: float = LOCK_CACHE_TTL,
        unhealthy_ttl: float = LOCK_PROBE_TTL,
        clock=time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._unhealthy_ttl = unhealthy_ttl
        self._clock = clock
        self._value = False
        self._next_probe = float("-inf")
        self._preferred: str | None = None
        self._unhealthy_until: dict[str, float] = {}
        self.probes = 0
        self.hits = 0

    def is_locked(self) -> bool:
        now = self._clock()
        if now < self._next_probe:
            self.hits += 1
            return self._value
        self.probes += 1
        self._unhealthy_until = {
            name: until
            for name, until in self._unhealthy_until.items()
            if until > now
        }
        locked, service, failed = probe_screen_lock(
            preferred=self._preferred, skip=set(self._unhealthy_until)
        )
        for name in failed:
            self._unhealthy_until[name] = now + self._unhealthy_ttl
        if service is None:
            # Nothing answered: keep the unlocked sentinel, stop asking.
            self._next_probe = now + self._unhealthy_ttl
        else:
            self._preferred = service
            self._next_probe = now + self._ttl
        self._value = locked
        return locked

    def set(self, locked: bool) -> None:
        """Adopt a signal-delivered value as fresh.

        Without this the cached probe would disagree with the value the
        ``ActiveChanged`` signal just applied, and the next poll would flip
        the lock state back — visible as lock/unlock flapping.
        """
        self._value = bool(locked)
        self._next_probe = self._clock() + self._ttl


def get_current_active_window() -> tuple:
    """Return ``(app_id, title, pid, exe, sandbox, mon, conn, window_id, ok)``.

    ``ok`` separates the two all-None cases: the call succeeded and nothing
    is focused (write an ``unfocused`` marker), versus the extension did not
    answer (write nothing — an outage must not be billed as unfocused time).
    """
    try:
        bus = _session_bus()
        proxy = bus.get_object(FOCUSED_BUS_NAME, FOCUSED_OBJECT_PATH)
        iface = dbus.Interface(proxy, FOCUSED_IFACE)
        data = json.loads(str(_iface_call(iface.Get)))
        if not data.get("focused"):
            return None, None, None, None, None, None, None, None, True
        app_id = data.get("app_id", "")
        title = data.get("title", "")
        pid = data.get("pid")
        window_id = data.get("window_id")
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
            window_id,
            True,
        )
    except Exception as exc:
        # No exc_info: this can fire on every poll during an outage, and the
        # frames never change. The session logs one WARNING per episode.
        logger.debug("DBus extension unavailable (transient): %s", exc)
        return None, None, None, None, None, None, None, None, False


def get_visible_windows() -> list:
    """Return visible-window list or [] sentinel on any failure."""
    try:
        bus = _session_bus()
        proxy = bus.get_object(FOCUSED_BUS_NAME, FOCUSED_OBJECT_PATH)
        iface = dbus.Interface(proxy, FOCUSED_IFACE)
        data = json.loads(str(_iface_call(iface.GetVisibleWindows)))
        if not isinstance(data, list):
            return []
        return data
    except Exception:
        logger.debug("get_visible_windows failed", exc_info=True)
        return []


def get_all_windows() -> list:
    """Return all open windows for the startup snapshot.

    Uses the extension ``GetAllWindows`` method when present (covers
    minimized, hidden, and other-workspace windows); falls back to
    :func:`get_visible_windows` with visible-only coverage.
    """
    try:
        bus = _session_bus()
        proxy = bus.get_object(FOCUSED_BUS_NAME, FOCUSED_OBJECT_PATH)
        iface = dbus.Interface(proxy, FOCUSED_IFACE)
        data = json.loads(str(_iface_call(iface.GetAllWindows)))
        if not isinstance(data, list):
            return []
        return data
    except Exception as e:
        logger.debug("GetAllWindows unavailable (%s); visible-only fallback", e)
        return get_visible_windows()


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
        # Success must be as visible as failure: a log where only failures are
        # written cannot prove which channel was armed (2026-11-04 evidence run).
        logger.info("Subscribed to ScreenSaver ActiveChanged signals")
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
        logger.info("Subscribed to login1 PrepareForSleep signals")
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
    monitor_id, monitor_connector, instance_id=None, proc_start_time=0,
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
        "instance_id": instance_id,
        "proc_start_time": proc_start_time,
    }


def ensure_instance(
    conn,
    app_id,
    app_name,
    pid,
    executable_path,
    sandbox_type,
    proc_start_time,
    now: int,
    username: str | None = None,
) -> dict:
    """Return the open instance for ``(pid, proc_start_time)`` or insert one.

    Recycled numeric pids carry a different kernel starttime and therefore
    resolve to a different instance row.
    """
    row = conn.execute(
        "SELECT id, app_id, app_name, start_time, executable_path,"
        " sandbox_type, pid, proc_start_time FROM usage_log"
        " WHERE pid = ? AND proc_start_time = ? AND is_closed = 0",
        (pid, int(proc_start_time)),
    ).fetchone()
    if row is not None:
        return {
            "instance_id": int(row[0]),
            "app_id": row[1],
            "app_name": row[2],
            "start_time": int(row[3]),
            "executable_path": row[4],
            "sandbox_type": row[5],
            "pid": row[6],
            "proc_start_time": int(row[7]),
        }
    instance_id = insert_instance(
        conn, app_id, app_name, int(now), executable_path, sandbox_type,
        pid, int(proc_start_time), username or CURRENT_USER,
    )
    logger.info(
        "Instance started: %s (%s) [PID: %s, sandbox: %s]",
        app_id, app_name, pid, sandbox_type,
    )
    return {
        "instance_id": int(instance_id),
        "app_id": app_id,
        "app_name": app_name,
        "start_time": int(now),
        "executable_path": executable_path,
        "sandbox_type": sandbox_type,
        "pid": pid,
        "proc_start_time": int(proc_start_time),
    }


def touch_instance(conn, instance_id: int, now: int) -> None:
    """Advance ``last_seen``; repeatable, never blocks the final close."""
    conn.execute(TOUCH_INSTANCE_SQL, (int(now), int(instance_id)))
    conn.commit()


def close_instance(conn, instance_id: int, now: int, reason: str) -> None:
    """Mark an instance closed with its final ``last_seen``."""
    cur = conn.execute(CLOSE_INSTANCE_SQL, (int(now), int(instance_id)))
    conn.commit()
    if cur.rowcount:
        logger.info("Instance closed [%s]: id=%s at %s", reason, instance_id, now)


def close_session(conn, session: dict, now: int, reason: str) -> None:
    """Legacy-named close: closes the wrapped instance (focus needs no close)."""
    instance_id = session.get("instance_id")
    if instance_id is None:
        return
    close_instance(conn, int(instance_id), int(now), reason)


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
    proc_start_time: int = 0,
) -> dict:
    """Legacy-named insert: ensures the instance and returns session data."""
    if not proc_start_time and pid:
        proc_start_time = get_proc_start_time(pid)
    inst = ensure_instance(
        conn, app_id, app_name, pid, executable_path, sandbox_type,
        proc_start_time, int(now), username,
    )
    logger.info(
        "Started: %s (%s) [PID: %s, sandbox: %s, monitor: %s(%s)]",
        app_id, app_name, pid, sandbox_type, monitor_connector, monitor_id,
    )
    return build_session_data(
        app_id, app_name, now, pid, executable_path, sandbox_type,
        monitor_id, monitor_connector,
        instance_id=inst["instance_id"], proc_start_time=inst["proc_start_time"],
    )


def heartbeat_session(conn, session: dict, now: float) -> None:
    """Legacy-named heartbeat: advances instance ``last_seen`` (repeatable)."""
    instance_id = session.get("instance_id")
    if instance_id is None:
        return
    touch_instance(conn, int(instance_id), int(now))


def close_all_sessions(conn, active_sessions: dict, reason: str, now: int | None = None) -> None:
    """Legacy-named helper; callers migrate to gap markers + reap."""
    ts = int(now if now is not None else time.time())
    for key in list(active_sessions.keys()):
        close_session(conn, active_sessions[key], ts, reason)
        del active_sessions[key]


class _TrackerApi:
    """The tracker's own functions, resolved in *this* module's globals at
    call time.

    Two loader realities force the indirection: spec-loaded contexts may
    never register ``sys.modules[__name__]`` (the RSS test's subprocess
    loads the file as ``'t'``), and a test file may re-load the tracker
    under the conftest's name — so the api must belong to the module
    copy whose ``SessionCollector`` is running, and a test patching that
    copy must reach the writes.
    """

    def __getattr__(self, name: str):
        try:
            return globals()[name]
        except KeyError:
            raise AttributeError(name) from None


_API = _TrackerApi()


def _store_for(conn_or_store):
    """Normalise the seam's input: a store passes through; a raw
    connection becomes the local store bound to this module copy's
    functions, so test patches on that copy keep reaching the writes."""
    if isinstance(conn_or_store, (SqliteStore, IpcStore)):
        return conn_or_store
    return SqliteStore(conn_or_store, api=_API)


class SessionCollector:
    """Focus + instance collector: one focus entry per monitor stream.

    ``active_focus`` mirrors the open tip of each monitor stream:
    ``key -> {instance_id, app_id, app_name}``. Writers only append to
    ``focus_events``; attention is derived by readers. ``active_sessions``
    is kept as an alias for the focus map.

    Clock: every ``now`` argument is epoch **milliseconds**
    (:func:`now_ms`), which is what ``focus_events.focus_time`` stores;
    ``usage_log.start_time``/``last_seen`` are seconds and are written as
    ``now // 1000``.
    """

    def __init__(self, conn_or_store, username: str | None = None) -> None:
        self.store = _store_for(conn_or_store)
        # Local-mode alias: legacy helpers and tests reach for the raw
        # connection; IPC mode has none — the daemon owns the file.
        self.conn = getattr(self.store, "conn", None)
        self.username = username or CURRENT_USER
        self.active_focus: dict[str, dict] = {}
        self.screen_locked = False
        self._open: dict[str, bool] = {}
        self._stream_monitors: dict[str, tuple] = {}
        # Millisecond timestamp of the last last_seen write (global throttle,
        # see TOUCH_INTERVAL): steady-state repolls must not cost a write each.
        self._last_touch = 0
        # Sampling counters: reported by PollSession so a dropped focus
        # switch is visible instead of only inferable from the DB.
        self.samples = 0
        self.focus_rows = 0
        self.duplicates = 0

    @property
    def active_sessions(self) -> dict[str, dict]:
        return self.active_focus

    @active_sessions.setter
    def active_sessions(self, value: dict[str, dict]) -> None:
        self.active_focus = value

    # -- stream state ---------------------------------------------------
    def _stream_is_open(self, key: str) -> bool:
        if key in self._open:
            return self._open[key]
        tip = self.store.stream_tip(key)
        is_open = tip is not None and tip[0] == KIND_FOCUS
        self._open[key] = is_open
        return is_open

    def _mark_open(self, key: str, is_open: bool) -> None:
        self._open[key] = is_open

    def _append_marker(self, key: str, kind: str, ts: int,
                       monitor_id=None, monitor_connector=None) -> None:
        self.store.append_focus_event(
            None, None, monitor_id, monitor_connector,
            key, kind, ts,
        )
        self._mark_open(key, False)

    def _append_global(self, kind: str, ts: int) -> None:
        self.store.append_focus_event(
            None, None, None, None, GLOBAL_MONITOR_KEY, kind, ts,
        )

    def _close_stream(self, key: str, kind: str, ts: int) -> None:
        if self._stream_is_open(key):
            mon_id, mon_conn = self._stream_monitors.get(key, (None, None))
            self._append_marker(key, kind, ts, mon_id, mon_conn)
        self.active_focus.pop(key, None)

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
        proc_start_time: int = 0,
        window_id: int | None = None,
    ) -> None:
        """Account one poll sample for the focused window (or lack thereof).

        A new focus event is appended whenever the focused window changes,
        where sameness is ``(instance, title, window)``: same-title windows
        of one process (e.g. several gnome-terminal windows under one
        server pid) still split focus via ``window_id``.

        ``now`` is **epoch milliseconds** (defaults to :func:`now_ms`):
        it feeds ``focus_events.focus_time`` directly and is narrowed to
        seconds for the ``usage_log`` columns.
        """
        ts = int(now) if now is not None else now_ms()
        self.samples += 1
        if app_id in IGNORE_APPS:
            app_id = None
            app_name = None
        if self.screen_locked:
            return
        monitor_id = normalize_monitor_id(monitor_id)
        monitor_connector = normalize_monitor_connector(monitor_connector)
        if app_id:
            key = monitor_key(monitor_id, monitor_connector)
            if not proc_start_time and pid:
                proc_start_time = get_proc_start_time(pid)
            inst = self.store.ensure_instance(
                app_id, app_name, pid, executable_path,
                sandbox_type, proc_start_time, ts // 1000, self.username,
            )
            # ensure_instance already stamped start_time on insert; only nudge
            # last_seen at most once per TOUCH_INTERVAL (heartbeat does the
            # rest), so a steady-state repoll costs a SELECT, not a write.
            if TOUCH_INTERVAL <= 0 or ts - self._last_touch >= TOUCH_INTERVAL * 1000:
                self.store.touch_instance(inst["instance_id"], ts // 1000)
                self._last_touch = ts
            current = self.active_focus.get(key)
            if (
                current
                and current.get("instance_id") == inst["instance_id"]
                and current.get("app_name") == app_name
                and current.get("window_id") == window_id
                and self._stream_is_open(key)
            ):
                # Steady state: the dominant path, and the one that looks like
                # "no focus events" in a log unless it says otherwise.
                self.duplicates += 1
                logger.debug(
                    "Focus unchanged: %s (%s) [monitor %s]",
                    app_id, app_name, key,
                )
                return  # same window repoll: no new event
            self.store.append_focus_event(
                inst["instance_id"], app_name, monitor_id,
                monitor_connector, key, KIND_FOCUS, ts, window_id,
            )
            self.focus_rows += 1
            self._mark_open(key, True)
            self._stream_monitors[key] = (monitor_id, monitor_connector)
            self.active_focus[key] = {
                "instance_id": inst["instance_id"],
                "app_id": app_id,
                "app_name": app_name,
                "window_id": window_id,
                "pid": pid,
                "executable_path": executable_path,
                "sandbox_type": sandbox_type,
                "monitor_id": monitor_id,
                "monitor_connector": monitor_connector,
                "start_time": ts,
            }
            logger.info(
                "Focus: %s (%s) [instance %s, monitor %s]",
                app_id, app_name, inst["instance_id"], key,
            )
        else:
            logger.debug(
                "No focused window (monitor=%s, connector=%s)",
                monitor_id, monitor_connector,
            )
            if monitor_id is not None or monitor_connector:
                key = monitor_key(monitor_id, monitor_connector)
                self._close_stream(key, KIND_UNFOCUSED, ts)
            else:
                for key in list(self.active_focus.keys()):
                    self._close_stream(key, KIND_UNFOCUSED, ts)

    def on_lock_changed(self, locked: bool, now: int | None = None) -> None:
        """``now`` is wall-clock ms (see :func:`now_ms`); markers store it as-is."""
        ts = int(now) if now is not None else now_ms()
        if locked == self.screen_locked:
            return
        self.screen_locked = locked
        if locked:
            logger.info("Screen locked — bounding focus (%d streams)", len(self.active_focus))
            for key in list(self.active_focus.keys()):
                self._close_stream(key, KIND_LOCKED, ts)
            self._append_global(KIND_LOCKED, ts)
        else:
            # Symmetry with the lock line: without it a lock/unlock pair can
            # not be read off the log, only off focus_events.
            logger.info("Screen unlocked — resuming focus accounting")
            self._append_global(KIND_UNLOCKED, ts)

    def on_sleep(self, sleeping: bool, now: int | None = None) -> None:
        """login1 PrepareForSleep: True bounds streams; False ends the gap.

        ``now`` is wall-clock ms.
        """
        ts = int(now) if now is not None else now_ms()
        if sleeping:
            logger.warning("Sleep signal — bounding focus streams")
            for key in list(self.active_focus.keys()):
                self._close_stream(key, KIND_SUSPENDED, ts)
            self._append_global(KIND_SUSPENDED, ts)
        else:
            self._append_global(KIND_RESUMED, ts)

    def check_suspend_gap(
        self, last_loop_ts: float, now_ts: float, threshold: int
    ) -> bool:
        """Bound tails when the wall-clock gap implies suspend."""
        if now_ts - last_loop_ts > threshold:
            logger.warning(
                "Suspend gap %.1fs > %ds; bounding focus streams",
                now_ts - last_loop_ts, threshold,
            )
            ts = int(now_ts * 1000)  # markers are ms; gap math stays in seconds
            for key in list(self.active_focus.keys()):
                self._close_stream(key, KIND_SUSPENDED, ts)
            self._append_global(KIND_SUSPENDED, ts)
            return True
        return False

    def on_resume_after_gap(self, now: int | None = None) -> None:
        """End a suspend gap so downtime stays out of attention and screen time."""
        ts = int(now) if now is not None else now_ms()
        self._append_global(KIND_RESUMED, ts)
        for key in list(self._open.keys()):
            if key != GLOBAL_MONITOR_KEY and self._stream_is_open(key):
                self._append_marker(key, KIND_RECOVERY, ts, *self._stream_monitors.get(key, (None, None)))

    def reap_dead_pids(self, focused_key: str | None = None, now: int | None = None) -> None:
        """Close open instances whose process identity no longer verifies."""
        ts = (int(now) if now is not None else now_ms()) // 1000  # usage_log: s
        rows = self.store.open_instances()
        for instance_id, pid, exe, start in rows:
            if is_pid_alive(pid, exe, int(start or 0)):
                continue
            self.store.close_instance(int(instance_id), ts, "pid-dead")
            for key, cur in list(self.active_focus.items()):
                if cur.get("instance_id") == instance_id and key != focused_key:
                    self.active_focus.pop(key, None)
                    self._mark_open(key, False)

    def reap_dead_instances(self, now: int | None = None) -> int:
        """Close all unverifiable open instances; return closed count."""
        ts = (int(now) if now is not None else now_ms()) // 1000  # usage_log: s
        rows = self.store.open_instances()
        closed = 0
        for instance_id, pid, exe, start in rows:
            if is_pid_alive(pid, exe, int(start or 0)):
                continue
            self.store.close_instance(int(instance_id), ts, "pid-dead")
            closed += 1
        return closed

    def heartbeat(self, now: float) -> None:
        """Advance ``last_seen`` for all verified-alive open instances.

        ``now`` is epoch **milliseconds** (collector clock); the column takes
        seconds, hence the narrowing.
        """
        ts = int(now) // 1000
        for instance_id, pid, exe, start in self.store.open_instances():
            if is_pid_alive(pid, exe, int(start or 0)):
                self.store.touch_instance(instance_id, ts)

    def recover_streams(self, now: int | None = None) -> int:
        """Append ``recovery`` markers for streams left open (no D-Bus).

        Split out of :meth:`snapshot_open_windows` so the loop can bound
        streams *before* sampling — recovery markers written after a sample
        would close a stream the sample just opened. Database only, so it is
        cheap enough to run on every transition.

        ``now`` is epoch ms (marker unit).
        """
        ts = int(now) if now is not None else now_ms()
        recovered = 0
        for key in self.store.monitor_keys():
            if key != GLOBAL_MONITOR_KEY and self._stream_is_open(key):
                mon_id, mon_conn = self._stream_monitors.get(key, (None, None))
                self._append_marker(key, KIND_RECOVERY, ts, mon_id, mon_conn)
                recovered += 1
        return recovered

    def snapshot_open_windows(
        self, now: int | None = None, recover: bool = True
    ) -> dict:
        """Record all currently open windows as instances (no focus invented).

        Idempotent: re-running upserts by ``(pid, proc_start_time)`` and
        creates no duplicates. Appends one ``recovery`` marker per monitor
        stream left open (e.g. after a crash) so downtime stays unbilled —
        unless ``recover`` is False because the caller already did it.

        This is the expensive half of the transition work: a blocking
        ``GetAllWindows`` plus per-window queries, which is why the poll
        loop runs it *after* the focus sample.

        ``now`` is epoch ms (marker unit); it is narrowed to seconds for the
        ``usage_log`` columns it touches.
        """
        ts = int(now) if now is not None else now_ms()
        recovered = self.recover_streams(ts) if recover else 0
        windows = get_all_windows()
        if not windows:
            logger.info("Snapshot: no windows returned")
            return {"instances": 0, "recovered": recovered}
        # Reconcile first: processes from a previous boot (or exited while the
        # tracker was down) fail identity proof and are marked closed, so the
        # upsert below cannot attach new windows to stale rows.
        self.reap_dead_instances(ts)
        instances = 0
        for item in windows:
            app_id = str(item.get("app_id", "") or "").strip()
            if app_id in IGNORE_APPS:
                continue
            pid = item.get("pid")
            if not pid:
                continue
            start = get_proc_start_time(pid) or 0
            exists = self.store.instance_find(pid, start)
            if exists is not None:
                continue
            app_name = str(item.get("title", "") or "")
            exe = get_executable_path(pid)
            sandbox = determine_sandbox_type(exe, item.get("sandboxed_app_id"))
            self.store.ensure_instance(
                app_id, app_name, pid, exe, sandbox,
                start, ts // 1000, self.username,
            )
            instances += 1
        logger.info("Snapshot: instances=%s recovered_streams=%s", instances, recovered)
        return {"instances": instances, "recovered": recovered}


def recover_visible_sessions(conn, active_sessions: dict, username: str | None = None) -> None:
    """Startup reconciliation: snapshot open windows as instances (no focus invented).

    Legacy-named wrapper around the snapshot path. ``active_sessions`` is the
    collector focus map and is left untouched; open DB streams are bounded
    with ``recovery`` markers inside the snapshot.
    """
    helper = SessionCollector(conn, username=username)
    helper.snapshot_open_windows()
    for key in list(active_sessions.keys()):
        active_sessions.pop(key, None)


def snapshot_open_windows(conn, username: str | None = None, now: int | None = None) -> dict:
    """Module-level startup snapshot (see ``SessionCollector.snapshot_open_windows``)."""
    return SessionCollector(conn, username=username).snapshot_open_windows(now=now)


# === CLI / main loop ===

def positive_float(value: str) -> float:
    """argparse type: seconds, fractions allowed, must be greater than zero."""
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number") from exc
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TimeCraft Wayland session collector")
    parser.add_argument("--dev", action="store_true",
                        help="temp-DB mode: isolated DB in $TMPDIR, stderr logs")
    parser.add_argument("--db-path", default=None)
    parser.add_argument("--log-path", default=None)
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        default=None,
        help="logging verbosity (default: DEBUG in --dev mode, otherwise INFO)",
    )
    parser.add_argument("--poll-interval", type=positive_float, default=None,
                        help="seconds between fallback polls (fractions allowed)")
    parser.add_argument("--heartbeat-interval", type=int, default=None)
    parser.add_argument("--no-wait", action="store_true",
                        help="skip waiting for the D-Bus service at startup")
    parser.add_argument("--no-subscribe", action="store_true",
                        help="disable signal subscription (poll only)")
    return parser.parse_args(argv)


def setup_logging(
    log_path: str | None, dev_mode: bool, log_level: str | None = None
) -> None:
    level = log_level or ("DEBUG" if dev_mode else "INFO")
    print("Tip: add --log-path /dev/stderr (or run with --dev) to see logs in the terminal")
    print(f"Logging to {'stderr' if dev_mode or not log_path else log_path} at {level}")
    if dev_mode or not log_path:
        logging.basicConfig(
            level=getattr(logging, level),
            format="%(asctime)s [%(levelname)s] %(message)s",
            stream=sys.stderr,
        )
    else:
        ensure_private_dir(os.path.dirname(os.path.abspath(log_path)))
        # No-op for device targets such as ``--log-path /dev/stderr``.
        ensure_private_file(log_path)
        logging.basicConfig(
            filename=log_path,
            level=getattr(logging, level),
            format="%(asctime)s [%(levelname)s] %(message)s",
        )


# === Poll session + loop drivers ===

# Minimum seconds between two signal-driven samples: a focus storm must not
# turn into a ``Get()`` storm. Leading edge samples immediately, trailing edge
# samples once after the burst, so the final state is never observed late.
SAMPLE_MIN_INTERVAL = get_env_float("TRACKER_SAMPLE_MIN_INTERVAL", 0.05, minimum=0.0)


class SampleThrottle:
    """Coalesce signal bursts into non-overlapping, rate-limited samples.

    Pure state machine: the driver injects ``schedule(delay, fn)`` (GLib idle
    or timeout), which keeps it testable without a main loop.

    * first request of a burst → sample now (leading edge);
    * further requests while one is queued → folded into it;
    * a request raised *during* a sample → one more sample afterwards
      (trailing edge), so the state the signal announced is observed;
    * consecutive samples are at least ``min_interval`` apart.
    """

    # Float noise on ``now - last_run`` must not turn a "time is up" into a
    # sub-nanosecond reschedule loop (observed as a spinning idle source).
    EPSILON = 1e-6

    def __init__(
        self,
        sample,
        schedule,
        min_interval: float = SAMPLE_MIN_INTERVAL,
        clock=time.monotonic,
    ) -> None:
        self._sample = sample
        self._schedule = schedule
        self._min = min_interval
        self._clock = clock
        self._pending = False
        self._queued = False
        self.last_run = float("-inf")
        self.runs = 0

    def request(self, *args, **kwargs) -> None:
        self._pending = True
        if not self._queued:
            self._queued = True
            self._schedule(0.0, self._drain)

    def _drain(self) -> None:
        self._queued = False
        if not self._pending:
            return
        delay = self._min - (self._clock() - self.last_run)
        if delay > self.EPSILON:
            self._queued = True
            self._schedule(delay, self._drain)
            return
        self._pending = False
        self.last_run = self._clock()
        self.runs += 1
        self._sample()
        if self._pending and not self._queued:  # raised during the sample
            self._queued = True
            self._schedule(0.0, self._drain)


class PollSession:
    """One collector run: shared state, a single poll iteration, shutdown.

    Two drivers run it:

    * :func:`run_glib` (preferred) — one GLib main loop drives both the poll
      timer *and* D-Bus signal dispatch, so ``FocusChanged`` can trigger an
      immediate sample instead of waiting out the poll timeout. Without a
      running loop the subscription registered by ``subscribe_focus_changed``
      never fires: dbus-python only invokes receivers from the GLib context.
    * :func:`run_blocking` — fallback for environments without GLib, where the
      wakeup flag can never be raised and only the poll timer fires.
    """

    def __init__(
        self,
        conn_or_store,
        collector: SessionCollector,
        poll_interval: float,
        heartbeat_interval: float,
        suspend_threshold: int,
    ) -> None:
        self.store = _store_for(conn_or_store)
        self.collector = collector
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval
        self.suspend_threshold = suspend_threshold
        self.stop = threading.Event()
        self.wakeup = SignalWakeup()
        self.lock_cache = ScreenLockCache()
        self.loop = None  # set by run_glib; None => flag-based wakeup only
        self.fatal: BaseException | None = None
        self.outage_since: float | None = None
        self.outage_bounded = False
        self.lock_disagreement_warned = False
        self.pending_recovery = False
        self.last_heartbeat = time.time()
        self.last_loop_ts = time.time()
        self.last_stats = time.time()
        self.last_reap = time.time()
        self.last_snapshot = time.time()
        self.throttle = SampleThrottle(
            self._run_step, self._schedule_step, min_interval=SAMPLE_MIN_INTERVAL
        )

    # -- driver control ---------------------------------------------------

    def request_stop(self, signum=None, frame=None) -> None:
        if signum is not None:
            logger.info("Signal %s received; shutting down", signum)
        self.stop.set()
        self.wakeup.notify()

    def notify(self, *args, **kwargs) -> None:
        """D-Bus signal target: ask the running driver for an immediate step.

        Under GLib the request goes through :class:`SampleThrottle`, which
        folds bursts into a leading plus a trailing sample at a bounded rate;
        steps are queued as idle sources so they never run re-entrantly inside
        a blocking D-Bus call. Without GLib this degrades to the coalescing
        wakeup flag of :class:`SignalWakeup`.
        """
        if self.loop is None:
            self.wakeup.notify()
        else:
            self.throttle.request(*args, **kwargs)

    def _schedule_step(self, delay: float, fn) -> None:
        """Run ``fn`` on the GLib loop: now (idle) or after ``delay`` seconds."""
        if delay <= 0:
            GLib.idle_add(fn)
        else:
            GLib.timeout_add(max(1, int(delay * 1000)), fn)

    def _run_step(self) -> bool:
        """Run one iteration; False tells the driver to stop looping.

        Every escape route is funnelled here: GLib discards exceptions raised
        inside callbacks, which would otherwise leave a running loop with no
        timers — a hang instead of a crash.
        """
        if self.stop.is_set():
            self._quit_loop()
            return False
        try:
            self.step()
        except BaseException as exc:  # pragma: no cover - driver safety net
            self.fatal = exc
            self._quit_loop()
            return False
        if self.stop.is_set():
            self._quit_loop()
            return False
        return True

    def _quit_loop(self) -> None:
        if self.loop is not None:
            self.loop.quit()

    def handle_lock_signal(self, locked: bool) -> None:
        """``ScreenSaver.ActiveChanged``: adopt the value, then account it.

        The cache must learn the new value too, otherwise the next probe
        returns the pre-signal state and the lock flips back.
        """
        self.lock_cache.set(locked)
        self.collector.on_lock_changed(locked)

    def handle_sleep_signal(self, sleeping: bool) -> None:
        """``login1.PrepareForSleep``: account suspend/resume transitions."""
        self.collector.on_sleep(sleeping)

    # -- one poll iteration ------------------------------------------------

    def step(self) -> None:
        now_ts = time.time()
        gap = self.collector.check_suspend_gap(
            self.last_loop_ts, now_ts, self.suspend_threshold
        )
        if gap:
            self.last_heartbeat = now_ts
        self.last_loop_ts = now_ts

        locked_now = self.lock_cache.is_locked()
        unlocking = not locked_now and locked_now != self.collector.screen_locked
        if locked_now != self.collector.screen_locked:
            self.collector.on_lock_changed(locked_now)

        # Bound streams first — database only, no D-Bus: recovery markers
        # written after a sample would close the stream the sample just opened.
        if gap and not locked_now:
            self.collector.on_resume_after_gap(int(now_ts * 1000))
        elif unlocking:
            self.collector.recover_streams(int(now_ts * 1000))

        if not self.collector.screen_locked:
            try:
                sample = get_current_active_window()
            except Exception:
                logger.exception("Error in polling loop (inner)")
                sample = (None,) * 8 + (False,)
            app_id, app_name, pid, exe, sandbox, mon_id, mon_conn, window_id, ok = sample
            if not ok:
                # Outage, not "nothing focused": observe() must not run, or
                # every failed call would close the streams as unfocused.
                self.note_outage(now_ts)
                self.note_lock_disagreement(now_ts)
            else:
                self.note_recovery(now_ts)
                now = now_ms()
                self.collector.observe(
                    app_id, app_name, pid, exe, sandbox, mon_id, mon_conn, now,
                    window_id=window_id,
                )

        # Enumerate open windows last: a blocking GetAllWindows plus per-window
        # queries — every millisecond spent there is a focus change nobody saw.
        # The periodic arm is what discovers windows that open in the
        # background and are never focused; recovery markers stay exclusive
        # to gap/unlock, where streams actually need bounding.
        snapshot_due = (
            SNAPSHOT_INTERVAL > 0
            and now_ts - self.last_snapshot >= SNAPSHOT_INTERVAL
        )
        if snapshot_due:
            self.last_snapshot = now_ts
        if (gap or unlocking or snapshot_due) and not self.collector.screen_locked:
            self.collector.snapshot_open_windows(int(now_ts * 1000), recover=False)

        if self.heartbeat_interval > 0:
            now = time.time()  # cadence bookkeeping stays in seconds
            if now - self.last_heartbeat >= self.heartbeat_interval:
                self.collector.heartbeat(now_ms())
                self.last_heartbeat = now

        # Reap is independent of the heartbeat (see REAP_INTERVAL): an open
        # row is billed to `now` by every reader, so a dead process that is
        # never closed keeps counting forever.
        now = time.time()
        if now - self.last_reap >= REAP_INTERVAL:
            self.last_reap = now
            self.collector.reap_dead_instances(now_ms())

        self.maybe_log_stats()

    def note_outage(self, now_ts: float) -> None:
        """Extension did not answer: hold streams open, then bound them.

        Before this, a failing ``Get()`` produced an all-None sample and the
        collector closed every stream as ``unfocused`` — downtime billed as
        attention-free focus time, indistinguishable from a real idle desktop.
        """
        if self.outage_since is None:
            self.outage_since = now_ts
            self.outage_bounded = False
            self.lock_disagreement_warned = False
            logger.warning(
                "Focused-window extension unavailable; holding focus streams open"
            )
            return
        if self.outage_bounded or now_ts - self.outage_since < OUTAGE_GRACE:
            return
        ts = int(now_ts * 1000)  # recovery marker is a focus_events row
        for key in list(self.collector.active_focus.keys()):
            self.collector._close_stream(key, KIND_RECOVERY, ts)
        self.outage_bounded = True
        logger.warning(
            "Extension silent for %.1fs; bounded open streams with recovery markers",
            now_ts - self.outage_since,
        )

    def note_recovery(self, now_ts: float) -> None:
        if self.outage_since is None:
            return
        logger.info(
            "Focused-window extension back after %.0fs; resuming focus accounting",
            now_ts - self.outage_since,
        )
        self.outage_since = None
        self.outage_bounded = False
        self.lock_disagreement_warned = False

    def note_lock_disagreement(self, now_ts: float) -> None:
        """Extension lost while every lock probe still says unlocked.

        On a real lock gnome-shell disables the extension (session mode ->
        ``unlock-dialog``) about a second *before* the shield reports active,
        so a short overlap is normal and ``OUTAGE_GRACE`` absorbs it — this is
        only asked when sampling continues, i.e. the state never became
        locked. An overlap that outlives the grace is the 2026-11-04 22:59
        episode: name gone, no ``ActiveChanged``, ``GetActive()`` False for
        the whole window. Say so once per episode instead of silently filing
        a lock that never registered as an outage (or vice versa).
        """
        if self.lock_disagreement_warned or self.outage_since is None:
            return
        if now_ts - self.outage_since < OUTAGE_GRACE:
            return
        if self.lock_cache.is_locked():
            return
        self.lock_disagreement_warned = True
        logger.warning(
            "Extension name gone for %.0fs while every lock probe still reports "
            "unlocked (no ActiveChanged, GetActive=False) — accounting this as "
            "an outage, not a lock; if the screen really locked, the ScreenSaver "
            "channel is blind",
            now_ts - self.outage_since,
        )

    def maybe_log_stats(self) -> None:
        """Periodic DEBUG summary: is sampling happening, is focus recorded?"""
        now = time.time()
        if now - self.last_stats < STATS_LOG_INTERVAL:
            return
        self.last_stats = now
        collector = self.collector
        logger.debug(
            "Sampling: samples=%d focus_rows=%d duplicates=%d"
            " (unchanged %.0f%% of samples)",
            collector.samples, collector.focus_rows, collector.duplicates,
            (100.0 * collector.duplicates / collector.samples)
            if collector.samples else 0.0,
        )

    def shutdown(self) -> None:
        ts = now_ms()
        for key in list(self.collector.active_focus.keys()):
            self.collector._close_stream(key, KIND_SHUTDOWN, ts)
        self.store.append_focus_event(
            None, None, None, None, GLOBAL_MONITOR_KEY, KIND_SHUTDOWN, ts,
        )
        self.store.close()
        logger.info("Tracker stopped")


def run_blocking(session: PollSession) -> None:
    """Poll-only driver (no GLib): timer cadence + wakeup flag."""
    while session._run_step():
        session.wakeup.wait(session.poll_interval)


def _add_unix_signal(signum: int, handler) -> None:
    """Attach ``signum`` to the running GLib loop (no Python handler involved).

    ``GLib.unix_signal_add`` lives in the ``GLibUnix`` namespace on current
    PyGObject and is deprecated at its old spelling; keep it only as fallback.
    """
    try:
        from gi.repository import GLibUnix
    except Exception:  # pragma: no cover - PyGObject without GLibUnix
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, handler)
        return
    if hasattr(GLibUnix, "signal_add"):
        GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signum, handler)
    else:  # pragma: no cover - very old GLibUnix
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, handler)


def run_glib(session: PollSession) -> None:
    """Preferred driver: one GLib loop for the poll timer *and* signals."""
    if session.stop.is_set():
        return
    if load_glib() is None:  # pragma: no cover - main() checks first
        raise RuntimeError("GLib driver requested but PyGObject is unavailable")
    loop = GLib.MainLoop()
    session.loop = loop
    try:
        GLib.timeout_add(
            max(1, int(session.poll_interval * 1000)), session._run_step
        )
        for sig in (signal.SIGTERM, signal.SIGINT):
            # GLib must own the signal while the loop runs: a Python handler
            # would not execute until the loop returned to the bytecode loop,
            # i.e. never.
            _add_unix_signal(sig, lambda s=sig: (session.request_stop(s), True)[1])
        loop.run()
    except KeyboardInterrupt:  # pragma: no cover - GLib owns SIGINT here
        session.request_stop(signal.SIGINT)
    finally:
        session.loop = None


def main(argv: list[str] | None = None) -> int:
    # Owner-only state regardless of the invoking shell's umask; the shipped
    # unit sets UMask=0077, this keeps --dev runs identical.
    os.umask(0o077)
    args = parse_args(argv)
    dev_dir = None
    if args.dev:
        dev_dir = tempfile.mkdtemp(prefix="timecraft-tracker-dev-")
        db_path = os.path.join(dev_dir, "usage.db")
        log_path = None
        poll_interval = args.poll_interval or 2
        heartbeat_interval = args.heartbeat_interval if args.heartbeat_interval is not None else 10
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

    setup_logging(log_path, args.dev, args.log_level)
    logger.info("=== TimeCraft tracker starting (dev=%s, db=%s) ===", args.dev, db_path)
    if not args.dev and is_ipc():
        # Managed mode: the daemon owns schema and directories, so the
        # collector never touches its home (OQ-1 skips init_db here).
        # --dev keeps its isolated temp DB: local by definition.
        logger.info("IPC mode: storage goes through %s", SOCKET_PATH)
        store = IpcStore()
    else:
        init_db(db_path)
        store = SqliteStore(open_db(db_path), api=_API)
    collector = SessionCollector(store)
    session = PollSession(
        store, collector, poll_interval, heartbeat_interval, suspend_threshold
    )

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, session.request_stop)
        except (OSError, ValueError):
            pass

    if not no_wait and not wait_for_dbus_service(
        stop=lambda: session.stop.is_set()
    ):
        if session.stop.is_set():
            logger.info("Startup interrupted; shutting down")
            return 0
        logger.error("Exiting: D-Bus service unavailable")
        return 1

    if not args.no_subscribe and dbus is not None:
        subscribe_focus_changed(session)
        subscribe_lock_sleep(
            session,
            on_lock=session.handle_lock_signal,
            on_sleep=session.handle_sleep_signal,
        )

    collector.snapshot_open_windows()
    session.last_heartbeat = time.time()
    session.last_loop_ts = time.time()
    glib = load_glib()
    logger.info(
        "Entering main loop (poll: %s s, heartbeat: %s s, suspend-threshold: %s s,"
        " driver: %s)",
        poll_interval, heartbeat_interval, suspend_threshold,
        "glib" if glib is not None else "blocking",
    )
    try:
        if glib is not None:
            run_glib(session)
        else:
            logger.warning(
                "GLib unavailable: D-Bus signals are never dispatched"
                " (poll fallback only)"
            )
            run_blocking(session)
        if session.fatal is not None:
            raise session.fatal
    except KeyboardInterrupt:
        logger.info("Termination signal received")
    except Exception:
        logger.exception("Fatal error in main loop")
        raise
    finally:
        session.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Headless tests for the session collector daemon (no GNOME session needed).

All D-Bus access is bypassed: tests drive :class:`SessionCollector` directly
with synthetic poll samples, plus real SQLite WAL files in ``tmp_path`` for
the persistence and multi-process stress tests.
"""

import importlib.util
import multiprocessing
import os
import sqlite3
import sys
import time

import pytest


def _load_tracker():
    path = os.path.join(os.path.dirname(__file__), "..", "wayland-usage-tracker.py")
    spec = importlib.util.spec_from_file_location("wayland_usage_tracker", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["wayland_usage_tracker"] = module
    spec.loader.exec_module(module)
    return module


tracker = _load_tracker()
from wayland_usage_tracker import SessionCollector


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / "usage.db")
    tracker.init_db(path)
    return path


@pytest.fixture()
def conn(db_path):
    connection = tracker.open_db(db_path)
    yield connection
    connection.close()


@pytest.fixture()
def collector(conn):
    return SessionCollector(conn, username="tester")


def open_rows(db_path):
    connection = sqlite3.connect(db_path)
    try:
        return connection.execute(
            "SELECT app_id, app_name, start_time, end_time, monitor_id,"
            " monitor_connector FROM usage_log ORDER BY id"
        ).fetchall()
    finally:
        connection.close()


# --- persistence -------------------------------------------------------

def test_init_db_enables_wal_and_busy_timeout(db_path):
    connection = sqlite3.connect(db_path)
    try:
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        connection.close()
    assert journal_mode.lower() == "wal"
    assert busy_timeout == 5000


def test_insert_window_session_uses_prepared_statement(conn, db_path):
    assert "INSERT INTO usage_log" in tracker.INSERT_WINDOW_SESSION_SQL
    row_id = tracker.insert_window_session(
        conn, "org.test.App", "Title", 1_700_000_000, "/usr/bin/app",
        "native", 1234, "tester", 0, "HDMI-1",
    )
    assert row_id == 1
    rows = open_rows(db_path)
    assert rows == [("org.test.App", "Title", 1_700_000_000, None, 0, "HDMI-1")]


def test_schema_has_monitor_columns(db_path):
    connection = sqlite3.connect(db_path)
    try:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(usage_log)")
        }
    finally:
        connection.close()
    assert {"monitor_id", "monitor_connector"} <= columns


# --- accounting ---------------------------------------------------------

def test_same_monitor_switch_closes_previous(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.B", "B", 101, None, "native", 0, "HDMI-1", now=1005)
    assert set(collector.active_sessions) == {"id:0"}
    assert collector.active_sessions["id:0"]["app_id"] == "app.B"
    rows = open_rows(db_path)
    assert len(rows) == 2
    assert rows[0][0] == "app.A" and rows[0][3] == 1005  # closed with end_time
    assert rows[1][0] == "app.B" and rows[1][3] is None  # still open


def test_rapid_switch_stress_zero_dropped(collector, db_path):
    """500 rapid focus switches: every switch closes exactly one session."""
    apps = [f"app.{i % 7}" for i in range(500)]
    ts = 10_000
    for i, app in enumerate(apps):
        collector.observe(app, f"Title {app}", 200 + i, None, "native",
                          0, "HDMI-1", now=ts + i)
    rows = open_rows(db_path)
    assert len(rows) == 500
    closed = [r for r in rows if r[3] is not None]
    assert len(closed) == 499  # all but the currently open session
    assert len(collector.active_sessions) == 1
    # No overlapping open sessions on the same monitor.
    starts = sorted(r[2] for r in rows)
    assert starts == list(range(10_000, 10_500))


def test_multi_monitor_accumulator_keeps_inactive_open(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.B", "B", 101, None, "native", 1, "DP-1", now=1001)
    assert set(collector.active_sessions) == {"id:0", "id:1"}
    # Focus switches on monitor 0; monitor 1 session stays open (inactive).
    collector.observe("app.C", "C", 102, None, "native", 0, "HDMI-1", now=1002)
    assert set(collector.active_sessions) == {"id:0", "id:1"}
    assert collector.active_sessions["id:1"]["app_id"] == "app.B"
    rows = open_rows(db_path)
    assert len(rows) == 3
    assert rows[1][3] is None  # inactive session still open


def test_unknown_monitor_key_fallback(collector):
    assert tracker.monitor_key(None, None) == "unknown"
    assert tracker.monitor_key(None, "HDMI-1") == "conn:HDMI-1"
    assert tracker.monitor_key(2, "DP-1") == "id:2"


def test_ignored_apps_never_logged(collector, db_path):
    for ignored in ("", "gnome-shell", "gjs", "org.gnome.Shell"):
        collector.observe(ignored, "x", 1, None, "native", 0, "HDMI-1", now=1000)
    assert collector.active_sessions == {}
    assert open_rows(db_path) == []


# --- lock / sleep / suspend ---------------------------------------------

def test_lock_closes_all_and_unlock_resumes(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.B", "B", 101, None, "native", 1, "DP-1", now=1000)
    collector.on_lock_changed(True, now=1010)
    assert collector.active_sessions == {}
    rows = open_rows(db_path)
    assert all(r[3] == 1010 for r in rows)
    # While locked, samples are ignored.
    collector.observe("app.C", "C", 102, None, "native", 0, "HDMI-1", now=1020)
    assert collector.active_sessions == {}
    assert len(open_rows(db_path)) == 2
    collector.on_lock_changed(False, now=1030)
    collector.observe("app.C", "C", 102, None, "native", 0, "HDMI-1", now=1030)
    assert set(collector.active_sessions) == {"id:0"}


def test_sleep_signal_closes_with_suspend_reason(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.on_sleep(True, now=1100)
    assert collector.active_sessions == {}
    rows = open_rows(db_path)
    assert rows[0][3] == 1100
    # Resume (False) does not create sessions by itself.
    collector.on_sleep(False, now=1200)
    assert collector.active_sessions == {}


def test_suspend_gap_detection(collector):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    assert collector.check_suspend_gap(1000.0, 1005.0, threshold=30) is False
    assert len(collector.active_sessions) == 1
    assert collector.check_suspend_gap(1000.0, 1100.0, threshold=30) is True
    assert collector.active_sessions == {}


def test_pid_dead_reaps_inactive_only(collector, db_path):
    own_pid = os.getpid()
    collector.observe("app.Focus", "F", own_pid, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.Dead", "D", 999_999_999, None, "native", 1, "DP-1", now=1000)
    collector.reap_dead_pids("id:0", now=1010)
    assert set(collector.active_sessions) == {"id:0"}
    rows = open_rows(db_path)
    dead = [r for r in rows if r[0] == "app.Dead"]
    assert dead[0][3] == 1010


def test_heartbeat_bumps_end_time(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.heartbeat(1005.0)
    rows = open_rows(db_path)
    assert rows[0][3] == 1005
    # Session still active (heartbeat must not close it).
    assert set(collector.active_sessions) == {"id:0"}


def test_signal_wakeup_poll_fallback_semantics():
    wakeup = tracker.SignalWakeup()
    assert wakeup.wait(0.01) is False  # poll timeout path
    wakeup.notify()
    assert wakeup.wait(0.01) is True  # signal path wakes immediately
    assert wakeup.wait(0.01) is False  # flag auto-clears


# --- concurrency / resources --------------------------------------------

def _reader_worker(db_path, rounds, errors):
    try:
        connection = sqlite3.connect(db_path, timeout=5.0)
        connection.execute("PRAGMA busy_timeout = 5000")
        for _ in range(rounds):
            connection.execute(
                "SELECT COUNT(*) FROM usage_log"
            ).fetchone()
        connection.close()
    except Exception as e:  # pragma: no cover - surfaced via queue
        errors.append(str(e))


def test_multi_process_read_write_no_locks(db_path):
    """Writers + readers hammer WAL concurrently: zero 'database is locked'."""
    manager = multiprocessing.Manager()
    errors = manager.list()
    readers = [
        multiprocessing.Process(
            target=_reader_worker, args=(db_path, 200, errors)
        )
        for _ in range(4)
    ]
    for proc in readers:
        proc.start()
    writer = tracker.open_db(db_path)
    try:
        for i in range(200):
            tracker.insert_window_session(
                writer, f"app.{i}", "t", 2_000_000 + i, None, "native",
                None, "tester", 0, "HDMI-1",
            )
    finally:
        writer.close()
    for proc in readers:
        proc.join(30)
    assert not [p for p in readers if p.exitcode != 0]
    lock_errors = [e for e in errors if "locked" in e.lower()]
    assert lock_errors == []
    assert list(errors) == []


def test_rss_under_30mb_after_stress(tmp_path):
    """Daemon footprint: isolated subprocess runs 2000 observations.

    Measured in a clean interpreter (not the pytest process) so the
    30 MiB budget reflects the real daemon, which imports stdlib +
    dbus only and holds one SQLite connection plus per-monitor dicts.
    """
    db_path = str(tmp_path / "usage.db")
    # NOTE: resource.getrusage().ru_maxrss is unreliable in containers
    # (reports 450+ MB while /proc says ~10 MB), so the probe reads the
    # kernel high-water mark VmHWM from /proc/self/status instead.
    probe = (
        "import importlib.util, sys;"
        "spec = importlib.util.spec_from_file_location("
        "'t', sys.argv[1]);"
        "m = importlib.util.module_from_spec(spec);"
        "spec.loader.exec_module(m);"
        "m.init_db(sys.argv[2]);"
        "c = m.open_db(sys.argv[2]);"
        "col = m.SessionCollector(c, username='probe');"
        "[col.observe(f'app.{i % 5}', 't', None, None, 'native',"
        " 0, 'HDMI-1', now=3000000 + i) for i in range(2000)];"
        "print([l for l in open('/proc/self/status')"
        " if l.startswith('VmHWM')][0].split()[1])"
    )
    script = os.path.join(
        os.path.dirname(__file__), "..", "wayland-usage-tracker.py"
    )
    import subprocess

    out = subprocess.run(
        ["python3", "-c", probe, script, db_path],
        capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    peak_kb = int(out.stdout.strip().split()[-1])
    assert peak_kb < 30 * 1024, f"RSS {peak_kb} KiB exceeds 30 MiB budget"


def test_poll_loop_is_not_busy_waiting():
    """Event-wait with 2 s default: 3 short iterations sleep ≈ wall time."""
    wakeup = tracker.SignalWakeup()
    interval = 0.05
    start = time.monotonic()
    for _ in range(3):
        wakeup.wait(interval)
    elapsed = time.monotonic() - start
    assert elapsed >= 3 * interval * 0.9
    assert tracker.POLL_INTERVAL == 2  # 2 s default keeps CPU < 0.5%


def test_dev_arg_parsing(tmp_path):
    args = tracker.parse_args(["--dev"])
    assert args.dev is True
    args = tracker.parse_args(["--db-path", str(tmp_path / "x.db"),
                               "--poll-interval", "5", "--no-subscribe"])
    assert args.poll_interval == 5
    assert args.no_subscribe is True

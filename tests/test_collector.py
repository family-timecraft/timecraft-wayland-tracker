"""Headless tests for the instance + focus-event collector (no GNOME needed).

All D-Bus access is bypassed: tests drive :class:`SessionCollector` directly
with synthetic poll samples, plus real SQLite WAL files in ``tmp_path`` for
the persistence and multi-process stress tests.

Model: ``usage_log`` holds one row per process instance (runtime clock:
``start_time``/``last_seen``/``is_closed``); ``focus_events`` holds one
append-only row per focus change or gap marker (attention clock, derived).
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


# Fixtures db_path/conn/collector/mock_bus live in conftest.py (shared with
# test_dbus_mock.py); do not redefine here.


def open_instances(db_path):
    connection = sqlite3.connect(db_path)
    try:
        return connection.execute(
            "SELECT app_id, app_name, start_time, last_seen, is_closed, pid"
            " FROM usage_log ORDER BY id"
        ).fetchall()
    finally:
        connection.close()


def open_events(db_path):
    connection = sqlite3.connect(db_path)
    try:
        return connection.execute(
            "SELECT usage_log_id, app_name, monitor_key, kind, focus_time"
            " FROM focus_events ORDER BY id"
        ).fetchall()
    finally:
        connection.close()


# --- persistence -------------------------------------------------------

def test_init_db_enables_wal_and_busy_timeout(db_path):
    connection = sqlite3.connect(db_path)
    try:
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
        tables = {
            r[0] for r in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        connection.close()
    assert journal_mode.lower() == "wal"
    assert busy_timeout == 5000
    assert {"usage_log", "focus_events"} <= tables


def test_insert_instance_uses_prepared_statement(conn, db_path):
    assert "INSERT INTO usage_log" in tracker.INSERT_INSTANCE_SQL
    row_id = tracker.insert_instance(
        conn, "org.test.App", "Title", 1_700_000_000, "/usr/bin/app",
        "native", 1234, 999, "tester",
    )
    assert row_id == 1
    rows = open_instances(db_path)
    assert rows == [("org.test.App", "Title", 1_700_000_000, 1_700_000_000, 0, 1234)]


def test_schema_has_identity_and_stream_indexes(db_path):
    connection = sqlite3.connect(db_path)
    try:
        indexes = {
            r[0]: r[1] for r in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
    finally:
        connection.close()
    assert "idx_open_identity" in indexes
    assert "idx_focus_stream" in indexes


def test_exe_read_failure_records_unknown(conn, db_path):
    row_id = tracker.insert_instance(
        conn, "org.test.App", "Title", 1000, None, None, 424242, 0, "tester",
    )
    assert row_id == 1
    sandbox = tracker.determine_sandbox_type(None, None)
    assert sandbox == "unknown"


# --- focus accounting --------------------------------------------------

def test_same_monitor_switch_appends_focus_events(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.B", "B", 101, None, "native", 0, "HDMI-1", now=1005)
    assert set(collector.active_focus) == {"id:0"}
    assert collector.active_focus["id:0"]["app_id"] == "app.B"
    assert len(open_instances(db_path)) == 2  # distinct pids -> distinct instances
    events = open_events(db_path)
    assert len(events) == 2
    assert all(e[3] == "focus" for e in events)
    assert [e[4] for e in events] == [1000, 1005]


def test_same_window_same_title_repoll_appends_nothing(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1000, window_id=11)
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1002, window_id=11)
    assert len(open_events(db_path)) == 1


def test_same_title_other_window_appends_event_same_instance(collector, db_path):
    """Several same-title windows of one server pid: one instance, split focus."""
    collector.observe("org.gnome.Terminal", "user@home: ~", 100, None, "native",
                      0, "HDMI-1", now=1000, window_id=11)
    collector.observe("org.gnome.Terminal", "user@home: ~", 100, None, "native",
                      0, "HDMI-1", now=1005, window_id=22)
    assert len(open_instances(db_path)) == 1
    events = open_events(db_path)
    assert len(events) == 2
    assert collector.active_focus["id:0"]["window_id"] == 22


def test_missing_window_id_merges_like_before(collector, db_path):
    """Old extension sends no window_id: same-title windows merge (documented)."""
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1005)
    assert len(open_events(db_path)) == 1


def test_title_drift_same_instance_appends_event(collector, db_path):
    collector.observe("app.A", "Doc v1", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.A", "Doc v2", 100, None, "native", 0, "HDMI-1", now=1005)
    assert len(open_instances(db_path)) == 1  # same (pid, start) -> same instance
    events = open_events(db_path)
    assert len(events) == 2
    assert [e[1] for e in events] == ["Doc v1", "Doc v2"]


def test_pid_change_same_app_new_instance(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.A", "A", 101, None, "native", 0, "HDMI-1", now=1005)
    assert len(open_instances(db_path)) == 2  # recycled/changed pid -> new instance
    assert len(open_events(db_path)) == 2


def test_rapid_switch_stress_zero_dropped(collector, db_path):
    """500 rapid focus switches: every switch appends exactly one event."""
    apps = [f"app.{i % 7}" for i in range(500)]
    ts = 10_000
    for i, app in enumerate(apps):
        collector.observe(app, f"Title {app}", 200 + i, None, "native",
                          0, "HDMI-1", now=ts + i)
    assert len(open_events(db_path)) == 500
    assert len(collector.active_focus) == 1
    starts = sorted(e[4] for e in open_events(db_path))
    assert starts == list(range(10_000, 10_500))


def test_multi_monitor_two_streams(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.B", "B", 101, None, "native", 1, "DP-1", now=1001)
    assert set(collector.active_focus) == {"id:0", "id:1"}
    collector.observe("app.C", "C", 102, None, "native", 0, "HDMI-1", now=1002)
    assert set(collector.active_focus) == {"id:0", "id:1"}
    assert collector.active_focus["id:1"]["app_id"] == "app.B"
    keys = sorted(e[2] for e in open_events(db_path))
    assert keys == ["id:0", "id:0", "id:1"]


def test_unknown_monitor_key_fallback(collector):
    assert tracker.monitor_key(None, None) == "unknown"
    assert tracker.monitor_key(None, "HDMI-1") == "conn:HDMI-1"
    assert tracker.monitor_key(2, "DP-1") == "id:2"


def test_ignored_apps_never_logged(collector, db_path):
    for ignored in ("", "gnome-shell", "gjs", "org.gnome.Shell"):
        collector.observe(ignored, "x", 1, None, "native", 0, "HDMI-1", now=1000)
    assert collector.active_focus == {}
    assert open_instances(db_path) == []
    assert open_events(db_path) == []


# --- lock / sleep / suspend ---------------------------------------------

def test_lock_bounds_stream_with_markers(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.on_lock_changed(True, now=1010)
    assert collector.active_focus == {}
    kinds = [e[3] for e in open_events(db_path)]
    assert kinds == ["focus", "locked", "locked"]  # stream + global
    # While locked, samples are ignored.
    collector.observe("app.C", "C", 102, None, "native", 0, "HDMI-1", now=1020)
    assert collector.active_focus == {}
    assert len(open_events(db_path)) == 3
    collector.on_lock_changed(False, now=1030)
    assert "unlocked" in [e[3] for e in open_events(db_path)]
    collector.observe("app.C", "C", 102, None, "native", 0, "HDMI-1", now=1030)
    assert set(collector.active_focus) == {"id:0"}
    # Instance stays open across the lock (runtime clock untouched).
    assert open_instances(db_path)[0][4] == 0


def test_sleep_signal_bounds_with_markers(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    collector.on_sleep(True, now=1100)
    assert collector.active_focus == {}
    kinds = [e[3] for e in open_events(db_path)]
    assert "suspended" in kinds
    # Resume ends the gap; instances were never closed.
    collector.on_sleep(False, now=1200)
    assert "resumed" in [e[3] for e in open_events(db_path)]
    assert open_instances(db_path)[0][4] == 0


def test_suspend_gap_detection(collector, db_path):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=1000)
    assert collector.check_suspend_gap(1000.0, 1005.0, threshold=30) is False
    assert len(collector.active_focus) == 1
    assert collector.check_suspend_gap(1000.0, 1100.0, threshold=30) is True
    assert collector.active_focus == {}
    assert "suspended" in [e[3] for e in open_events(db_path)]


def test_reap_dead_closes_instance_not_stream(collector, db_path):
    own_pid = os.getpid()
    collector.observe("app.Focus", "F", own_pid, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.Dead", "D", 999_999_999, None, "native", 1, "DP-1", now=1000)
    collector.reap_dead_pids("id:0", now=1010)
    rows = {r[0]: r for r in open_instances(db_path)}
    assert rows["app.Dead"][4] == 1  # closed
    assert rows["app.Focus"][4] == 0  # alive instance stays open


def test_heartbeat_repeatable_then_close(collector, db_path):
    own_pid = os.getpid()
    # Collector clock is epoch ms; usage_log columns are seconds (div 1000).
    collector.observe("app.A", "A", own_pid, None, "native", 0, "HDMI-1",
                      now=1_000_000)
    collector.heartbeat(1_005_000)
    collector.heartbeat(1_010_000)
    rows = open_instances(db_path)
    assert rows[0][3] == 1010  # last_seen advances repeatedly (old bug frozen it)
    instance_id = collector.active_focus["id:0"]["instance_id"]
    tracker.close_instance(collector.conn, instance_id, 1020, "test")
    assert open_instances(db_path)[0][4] == 1


def test_touch_is_throttled_off_the_hot_path(
    collector, db_path, tracker_module, monkeypatch
):
    """Steady-state repolls must not write: one touch per TOUCH_INTERVAL.

    Patches ``tracker_module`` (the conftest module the collector fixture is
    built from), not this file's own re-loaded copy of the tracker.
    """
    assert tracker_module.TOUCH_INTERVAL > 0
    writes = []
    monkeypatch.setattr(
        tracker_module, "touch_instance", lambda *args, **kwargs: writes.append(args)
    )
    # now is epoch ms; TOUCH_INTERVAL is seconds, hence the 5000 ms window.
    for ts in (1_000_000, 1_000_001, 1_000_002, 1_000_004):  # same window
        collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                          now=ts, window_id=1)
    assert len(writes) == 1  # only the first observation wrote
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1_010_000, window_id=1)  # 10 s later, past the interval
    assert len(writes) == 2
    assert collector._last_touch == 1_010_000
    # usage_log takes the narrowed value, not the millisecond stamp
    assert writes[-1][2] == 1_010_000 // 1000


def test_snapshot_inserts_instances_no_focus(collector, db_path, mock_bus):
    from tests.conftest import focus_payload
    mock_bus["all"] = [
        dict(focus_payload("app.A", "A", pid=os.getpid()), focused=True),
        dict(focus_payload("app.B", "B", pid=999_999_999 + 7), focused=False),
    ]
    summary = collector.snapshot_open_windows(now=2000)
    assert summary["instances"] == 2
    assert open_events(db_path) == []  # snapshot invents no focus
    summary = collector.snapshot_open_windows(now=2001)
    assert summary["instances"] == 0  # idempotent


def test_collector_recovers_on_next_poll_after_in_place_cleanup(
    collector, db_path, mock_bus
):
    """When usage_log/focus_events are cleaned in place while the collector is
    running, the next observe() poll mints a new instance_id (bypassing the
    in-memory active_focus/_open deduplication gate) and snapshot_open_windows
    re-creates closed background instances.
    """
    from tests.conftest import focus_payload

    own_pid = os.getpid()
    collector.observe(
        "app.A", "A", own_pid, None, "native", 0, "HDMI-1", now=1_000_000, window_id=7
    )
    first_instance_id = collector.active_focus["id:0"]["instance_id"]
    assert collector._open.get("id:0") is True

    # Simulate scoped cleanup at cutoff lo = 1_500 s (1_500_000 ms):
    # pre-cutoff open instance is clamped and closed, and in-period focus events
    # are deleted.
    ext = sqlite3.connect(db_path)
    try:
        ext.execute(
            "UPDATE usage_log SET last_seen = 1500, is_closed = 1"
            " WHERE start_time < 1500 AND is_closed = 0"
        )
        ext.execute("DELETE FROM focus_events WHERE focus_time >= 1000000")
        ext.commit()
    finally:
        ext.close()

    # Next poll of the exact same focused window (no focus switch) must mint a
    # fresh open instance and append a fresh focus event.
    collector.observe(
        "app.A", "A", own_pid, None, "native", 0, "HDMI-1", now=1_502_000, window_id=7
    )
    second_instance_id = collector.active_focus["id:0"]["instance_id"]
    assert second_instance_id > first_instance_id
    instances = open_instances(db_path)
    assert len(instances) == 2
    assert instances[0][4] == 1  # clamped pre-cutoff row closed
    assert instances[1][4] == 0  # newly minted row open
    events = open_events(db_path)
    assert len(events) == 1
    assert events[0][0] == second_instance_id
    assert events[0][4] == 1_502_000

    # Background window whose pre-cutoff row was closed is re-snapshotted
    # because snapshot_open_windows checks is_closed = 0.
    ext = sqlite3.connect(db_path)
    try:
        ext.execute("UPDATE usage_log SET is_closed = 1 WHERE is_closed = 0")
        ext.commit()
    finally:
        ext.close()
    mock_bus["all"] = [
        dict(focus_payload("app.A", "A", pid=own_pid), focused=False),
    ]
    summary = collector.snapshot_open_windows(now=1_560_000)
    assert summary["instances"] == 1


def test_proc_start_time_is_stable_process_start_not_vsize():
    """Regression: field 22 (starttime) is stable; field 23 (vsize) is not.

    Using vsize as identity forked a new instance on every poll for a
    still-open app (same pid, ever-changing identity value).
    """
    own = os.getpid()
    first = tracker.get_proc_start_time(own)
    assert first > 0
    # Allocate to move vsize, then re-read: starttime must not move.
    _sink = [object() for _ in range(20000)]
    assert tracker.get_proc_start_time(own) == first
    # Cross-check against an independent parse of /proc/self/stat.
    with open(f"/proc/{own}/stat") as handle:
        raw = handle.read()
    assert int(raw.rsplit(")", 1)[-1].split()[19]) == first
    assert tracker.get_proc_start_time(999_999_999) == 0
    assert tracker.get_proc_start_time(None) == 0


def test_same_live_pid_reuses_one_instance(collector, db_path):
    """A still-open app resolves to one instance across polls."""
    own_pid = os.getpid()
    collector.observe("app.A", "A", own_pid, None, "native", 0, "HDMI-1", now=1000)
    collector.observe("app.A", "A", own_pid, None, "native", 0, "HDMI-1", now=1005)
    rows = open_instances(db_path)
    assert len(rows) == 1
    assert rows[0][5] == own_pid
    assert len(open_events(db_path)) == 1


def test_legacy_db_is_backed_up_and_recreated(tmp_path):
    """Old-schema databases are discarded (moved aside), never migrated."""
    db = str(tmp_path / "usage.db")
    old = sqlite3.connect(db)
    try:
        old.execute(
            "CREATE TABLE usage_log (id INTEGER PRIMARY KEY, app_id TEXT,"
            " app_name TEXT, start_time INTEGER, end_time INTEGER)"
        )
        old.execute("INSERT INTO usage_log VALUES (1, 'x', 'X', 5, 9)")
        old.commit()
    finally:
        old.close()
    tracker.init_db(db)
    assert len(list(tmp_path.glob("usage.db.bak.*"))) == 1
    conn = sqlite3.connect(db)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(usage_log)")}
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"last_seen", "is_closed"} <= cols
    assert "focus_events" in tables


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
        "[col.observe(f'app.{i % 5}', 't', 100000+i, None, 'native',"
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
                               "--poll-interval", "5", "--no-subscribe",
                               "--log-level", "debug"])
    assert args.poll_interval == 5
    assert args.no_subscribe is True
    assert args.db_path == str(tmp_path / "x.db")
    assert args.log_level == "DEBUG"

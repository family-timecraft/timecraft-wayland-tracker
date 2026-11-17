"""Cross-language parity (§15.1 a-i): one fixture, two implementations.

The tracker's Python store and the daemon's Rust ops must produce the
same database from the same calls — the containment for having the
write path in two languages. The daemon side runs against isolated
``STATE_DIRECTORY``/``RUNTIME_DIRECTORY`` copies so a developer's real
state is never touched.

Skipped unless a daemon binary is at hand (``TIMECRAFT_DAEMON``, or the
sibling desktop checkout's debug build): this suite stays runnable on
its own, and gains the parity proof wherever both checkouts exist.
"""

import os
import signal
import sqlite3
import subprocess
import time

import pytest

import storage

_HERE = os.path.dirname(os.path.abspath(__file__))
DAEMON_BIN = os.environ.get("TIMECRAFT_DAEMON") or os.path.join(
    _HERE, "..", "..", "timecraft-desktop-linux", "src-tauri", "target",
    "debug", "timecraft-daemon",
)

pytestmark = pytest.mark.skipif(
    not os.path.isfile(DAEMON_BIN), reason="daemon binary not built"
)


def drive(store):
    """The shared fixture: every store operation the collector uses, in
    collector order, with fixed clocks so both sides stamp the same
    values. Returns the two instance views and the read answers."""
    inst_a = store.ensure_instance(
        "org.test.Parity", "Parity", 4321, "/usr/bin/parity", "native", 99,
        1_794_657_600, "tester",
    )
    store.touch_instance(inst_a["instance_id"], 1_794_657_660)
    store.append_focus_event(
        inst_a["instance_id"], "Parity", 1, "DP-1", "DP-1", "focus",
        1_794_657_660_000, 7,
    )
    store.append_focus_event(
        None, None, None, None, "DP-1", "unfocused", 1_794_657_661_000,
    )
    inst_b = store.ensure_instance(
        "org.test.Deg", None, 7777, None, "native", 0, 1_794_657_600, "tester",
    )
    reads = {
        "open": store.open_instances(),
        "tip": store.stream_tip("DP-1"),
        "tip_absent": store.stream_tip("eDP-1"),
        "keys": store.monitor_keys(),
        "find_a": store.instance_find(4321, 99),
        "find_b": store.instance_find(7777, 0),
        "find_miss": store.instance_find(4321, 100),
    }
    return inst_a, inst_b, reads


@pytest.fixture()
def daemon(tmp_path):
    state = tmp_path / "state"
    runtime = tmp_path / "run"
    state.mkdir()
    runtime.mkdir()
    log = open(tmp_path / "daemon.log", "wb")
    env = dict(os.environ)
    env["STATE_DIRECTORY"] = str(state)
    env["RUNTIME_DIRECTORY"] = str(runtime)
    proc = subprocess.Popen([DAEMON_BIN], env=env, stdout=log, stderr=subprocess.STDOUT)
    sock = runtime / "timecraft.sock"
    deadline = time.monotonic() + 15
    try:
        while time.monotonic() < deadline and not sock.exists():
            if proc.poll() is not None:
                log.close()
                tail = (tmp_path / "daemon.log").read_text(errors="replace")
                pytest.fail(f"daemon exited {proc.returncode}:\n{tail[-2000:]}")
            time.sleep(0.05)
        if not sock.exists():
            pytest.fail("daemon did not bind its socket in time")
        yield {"socket": str(sock), "state": str(state)}
    finally:
        log.close()
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def dump(db_path):
    """Both tables, column for column, in insertion order."""
    conn = sqlite3.connect(str(db_path))
    try:
        usage = conn.execute(
            "SELECT app_id, app_name, start_time, last_seen, executable_path,"
            " sandbox_type, pid, proc_start_time, username, is_closed"
            " FROM usage_log ORDER BY id"
        ).fetchall()
        focus = conn.execute(
            "SELECT usage_log_id, app_name, window_id, monitor_id,"
            " monitor_connector, monitor_key, kind, focus_time"
            " FROM focus_events ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return usage, focus


def test_the_same_fixture_lands_identically_in_both_languages(
    tracker_module, tmp_path, daemon
):
    # Python side: the tracker's own schema and store.
    py_db = tmp_path / "python.db"
    tracker_module.init_db(str(py_db))
    py_conn = tracker_module.open_db(str(py_db))
    py_a, py_b, py_reads = drive(storage.SqliteStore(py_conn, api=tracker_module))
    py_conn.close()

    # Daemon side: the same calls over the wire, against the peer uid's
    # store — the daemon binds its store to our uid, never a claim.
    ipc_a, ipc_b, ipc_reads = drive(storage.IpcStore(daemon["socket"]))

    # The returned views and every read answer agree, key for key.
    assert py_a == ipc_a, "ensure_instance's view is identical"
    assert py_b == ipc_b
    assert py_reads == ipc_reads, "the four reads answer the same values"

    # And both databases hold the same rows, column for column.
    daemon_db = os.path.join(daemon["state"], "users", str(os.getuid()), "usage.db")
    assert os.path.isfile(daemon_db), "the daemon provisioned the peer uid's store"
    assert dump(py_db) == dump(daemon_db)

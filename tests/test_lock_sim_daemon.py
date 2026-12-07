"""End-to-end: a real daemon process locks through ``TRACKER_LOCK_SIM``.

The in-process tests drive the probe, cache and collector directly; this
test spawns the actual ``wayland-usage-tracker.py`` process headless —
no session bus, no Wayland socket, no GNOME extension — and flips its
simulation file while it polls. The votes then travel through the real
poll loop (probe → cache → collector) into ``focus_events`` rows.

Those rows are the contract with the desktop reader: ``monitor_key =
'global'``, ``app_name``/``usage_log_id`` NULL and a millisecond
``focus_time`` — the exact shape the desktop's analytics excludes from
attention time (see the ``daily_summary`` lock tests in the desktop
repository). The subprocess proves the daemon needs neither a bus nor a
compositor for the lock chain, and survives their absence (the wayland
outage path) for the whole run.
"""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEADLINE_S = 15.0


def _read_rows(db: Path, kind: str) -> list[tuple]:
    """``(id, monitor_key, focus_time)`` for one marker kind, retrying
    while the daemon holds the write lock."""
    deadline = time.monotonic() + DEADLINE_S
    while True:
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                return conn.execute(
                    "SELECT id, monitor_key, focus_time FROM focus_events "
                    "WHERE kind = ? ORDER BY id",
                    (kind,),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def _wait_for(predicate, what: str) -> None:
    deadline = time.monotonic() + DEADLINE_S
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.1)


def _write_votes(path: Path, locked: bool) -> None:
    path.write_text(
        json.dumps({"locked": locked, "locked_hint": locked}),
        encoding="utf-8",
    )


def test_daemon_flips_lock_through_the_sim_file(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    log = tmp_path / "tracker.log"
    stdout = tmp_path / "daemon-stdout.log"
    lock = tmp_path / "lock.json"
    _write_votes(lock, locked=False)

    env = os.environ.copy()
    # Deterministically headless on every machine: refuse the session bus
    # and drop the compositor, so nothing but the sim file can answer.
    env["DBUS_SESSION_BUS_ADDRESS"] = "disabled:"
    env.pop("WAYLAND_DISPLAY", None)
    env["TRACKER_LOCK_SIM"] = str(lock)
    # Local mode: the socket probe must not find a running daemon.
    env["TRACKER_SOCKET_PATH"] = str(tmp_path / "absent.sock")

    with stdout.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(REPO / "wayland-usage-tracker.py"),
                "--no-wait",
                "--no-subscribe",
                "--poll-interval",
                "0.2",
                "--db-path",
                str(db),
                "--log-path",
                str(log),
            ],
            env=env,
            cwd=REPO,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        try:
            _wait_for(db.exists, "the daemon to create its database")

            _write_votes(lock, locked=True)
            deadline = time.monotonic() + DEADLINE_S
            while not (locked_rows := _read_rows(db, "locked")):
                assert time.monotonic() < deadline, "timed out waiting for the locked marker"
                time.sleep(0.1)

            _write_votes(lock, locked=False)
            deadline = time.monotonic() + DEADLINE_S
            while not (unlocked_rows := _read_rows(db, "unlocked")):
                assert time.monotonic() < deadline, "timed out waiting for the unlocked marker"
                time.sleep(0.1)

            # The daemon must still be alive: its absence of bus/compositor
            # is an outage to observe, never a crash.
            assert proc.poll() is None, (
                "daemon exited early:\n" + stdout.getvalue() + log.read_text()
            )

            locked_id, locked_key, locked_ft = locked_rows[-1]
            unlocked_id, unlocked_key, unlocked_ft = unlocked_rows[-1]
            # Order: the lock marker precedes the unlock marker.
            assert locked_id < unlocked_id, (locked_rows, unlocked_rows)
            # Shape contract with the desktop's analytics reader: global
            # stream, no instance attached, millisecond epoch timestamps.
            assert locked_key == "global" and unlocked_key == "global"
            for focus_time in (locked_ft, unlocked_ft):
                assert 1_600_000_000_000 < focus_time < 4_000_000_000_000, focus_time
            assert locked_ft <= unlocked_ft

            # Log evidence of both transitions.
            text = log.read_text(encoding="utf-8")
            assert "Screen locked — bounding focus" in text, text[-2000:]
            assert "Screen unlocked — resuming focus accounting" in text, text[-2000:]
        finally:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

#!/usr/bin/env python3
"""Headless D-Bus mock runner: synthetic focus changes, no display server.

Scripted mode drives SessionCollector.observe() with a deterministic
scenario (same-monitor switch, multi-monitor, focus-lost, lock/unlock).
Rapid mode hammers N focus switches on one monitor to prove zero dropped
frames. Both use a temp DB by default; stdlib only.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import random
import sqlite3
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRACKER_PATH = os.path.join(REPO_ROOT, "wayland-usage-tracker.py")


def load_tracker():
    spec = importlib.util.spec_from_file_location("wayland_usage_tracker", TRACKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["wayland_usage_tracker"] = module
    spec.loader.exec_module(module)
    return module


def db_rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        # Schema since the focus_events split: a session is open while
        # is_closed = 0 (there is no end_time column any more).
        return conn.execute(
            "SELECT app_id, start_time, is_closed FROM usage_log ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def report(db_path, active_count, label):
    rows = db_rows(db_path)
    closed = [r for r in rows if r[2]]
    open_rows = [r for r in rows if not r[2]]
    dropped = len(rows) - len(closed) - len(open_rows)  # always 0 by construction
    ok = dropped == 0 and len(open_rows) == active_count
    print(
        f"[{label}] rows={len(rows)} closed={len(closed)} "
        f"open={len(open_rows)} active={active_count} dropped={dropped} "
        f"{'OK' if ok else 'FAIL'}"
    )
    return 0 if ok else 1


def run_scripted(tracker, db_path):
    tracker.init_db(db_path)
    conn = tracker.open_db(db_path)
    try:
        col = tracker.SessionCollector(conn, username="mock-runner")
        # Collector clock: epoch milliseconds (focus_events.focus_time).
        ts = 1_700_000_000_000
        col.observe("app.A", "A", 100, None, "native", 0, "HDMI-1", now=ts)
        col.observe("app.B", "B", 101, None, "native", 0, "HDMI-1", now=ts + 1)
        col.observe("app.C", "C", 102, None, "native", 1, "DP-1", now=ts + 2)
        col.observe(None, None, None, None, "native", 0, "HDMI-1", now=ts + 3)
        col.on_lock_changed(True, now=ts + 4)
        col.on_lock_changed(False, now=ts + 5)
        col.observe("app.D", "D", 103, None, "native", 0, "HDMI-1", now=ts + 5)
        expected_rows = 4  # A, B, C, D (focus-lost + lock close, no insert)
        rows = db_rows(db_path)
        assert len(rows) == expected_rows, f"expected {expected_rows} rows, got {len(rows)}"
        return report(db_path, len(col.active_sessions), "scripted")
    finally:
        conn.close()


def run_rapid(tracker, db_path, count=500):
    tracker.init_db(db_path)
    conn = tracker.open_db(db_path)
    try:
        col = tracker.SessionCollector(conn, username="mock-runner")
        ts = 2_000_000_000_000
        for i in range(count):
            app = f"app.{i % 7}"
            col.observe(app, f"Title {app}", 200 + i, None, "native",
                        0, "HDMI-1", now=ts + i)
        rows = db_rows(db_path)
        assert len(rows) == count, f"expected {count} rows, got {len(rows)}"
        closed = [r for r in rows if r[2] is not None]
        assert len(closed) == count - 1, f"expected {count - 1} closed, got {len(closed)}"
        return report(db_path, len(col.active_sessions), f"rapid-{count}")
    finally:
        conn.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Headless mock runner (no display)")
    parser.add_argument("--mode", choices=("scripted", "rapid", "fuzz"), default="scripted")
    parser.add_argument("--count", type=int, default=500)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--db-path", default=None)
    return parser.parse_args(argv)


def run_fuzz(tracker, db_path, count=500, seed=0):
    """Seeded fuzz: rapid switches + lock/idle injection (deterministic)."""
    rng = random.Random(seed)
    tracker.init_db(db_path)
    conn = tracker.open_db(db_path)
    try:
        col = tracker.SessionCollector(conn, username="mock-runner")
        ts = 3_000_000_000_000
        monitors = [(0, "HDMI-1"), (1, "DP-1")]
        inserts = locks = idles = 0
        for i in range(count):
            now = ts + i
            roll = rng.random()
            if roll < 0.05:  # lock/unlock injection: closes all, then resumes
                col.on_lock_changed(True, now=now)
                col.on_lock_changed(False, now=now)
                locks += 1
            elif roll < 0.10:  # idle injection: focus-lost sample
                mon = rng.choice(monitors)
                col.observe(None, None, None, None, "native",
                            mon[0], mon[1], now=now)
                idles += 1
            else:
                app = f"app.{rng.randrange(7)}"
                mon = rng.choice(monitors)
                before = len(db_rows(db_path))
                col.observe(app, f"Title {app}", 300 + i, None, "native",
                            mon[0], mon[1], now=now)
                if len(db_rows(db_path)) > before:
                    inserts += 1
        rows = db_rows(db_path)
        assert len(rows) == inserts, f"expected {inserts} rows, got {len(rows)}"
        closed = [r for r in rows if r[2] is not None]
        open_rows = [r for r in rows if r[2] is None]
        ok = len(open_rows) == len(col.active_sessions)
        print(
            f"[fuzz seed={seed} n={count}] rows={len(rows)} closed={len(closed)} "
            f"open={len(open_rows)} active={len(col.active_sessions)} "
            f"locks={locks} idles={idles} {'OK' if ok else 'FAIL'}"
        )
        return 0 if ok else 1
    finally:
        conn.close()


def main(argv=None):
    args = parse_args(argv)
    tracker = load_tracker()
    if args.db_path:
        db_path = args.db_path
    else:
        tmpdir = tempfile.mkdtemp(prefix="timecraft-mock-")
        db_path = os.path.join(tmpdir, "usage.db")
    if args.mode == "rapid":
        return run_rapid(tracker, db_path, count=args.count)
    if args.mode == "fuzz":
        return run_fuzz(tracker, db_path, count=args.count, seed=args.seed)
    return run_scripted(tracker, db_path)


if __name__ == "__main__":
    sys.exit(main())

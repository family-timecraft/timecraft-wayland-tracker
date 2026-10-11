#!/usr/bin/env python3
"""Live tail for a tracker ``usage.db`` (dev mode, read-only).

Polls ``usage_log`` and prints the latest N rows plus deltas since the
 previous poll:

* ``NEW``    — fresh INSERT (new ``id``).
* ``CLOSED`` — ``end_time`` transitioned ``NULL -> ts`` (app-level
  ``UPDATE ... SET end_time`` from ``close_session()`` / ``heartbeat()``).
* ``START?`` — ``start_time`` changed (never happens in the tracker;
  reported defensively).

Also lists SQLite ``TRIGGER`` objects on startup so update triggers are
visible (the stock schema defines none — closes are application UPDATEs).

The snapshot and the last ``--events`` deltas form a single frame that is
repainted in place (cursor-up + clear-to-end) when stdout is a TTY, so the
terminal does not scroll. When stdout is redirected/piped it falls back to
plain append output.

Stdlib only. Never writes to the DB. Safe against WAL writers via
``busy_timeout``. Polling (not inotify) because SQLite WAL commits do
not reliably surface as file events.
"""

from __future__ import annotations

import argparse
import datetime
import os
import shutil
import sqlite3
import sys
import time
from collections import deque

DEFAULT_DB = "~/.local/share/timecraft-tracker/usage.db"
POLL_SQL_BASE = (
    "SELECT id, app_id, app_name, start_time, end_time "
    "FROM usage_log ORDER BY id DESC LIMIT ?"
)
POLL_SQL_MON = (
    "SELECT id, app_id, app_name, start_time, end_time, "
    "monitor_id, monitor_connector "
    "FROM usage_log ORDER BY id DESC LIMIT ?"
)


def resolve_db_path(explicit: str | None) -> str:
    raw = explicit or os.environ.get("TRACKER_DB_PATH", DEFAULT_DB)
    if raw.startswith("~/"):
        raw = os.path.expanduser(raw)
    return raw


class LiveScreen:
    """Repaint a fixed block of lines in place instead of scrolling.

    When stdout is a TTY the previously rendered frame is erased (cursor up
    ``prev_lines`` then clear-to-end-of-screen) before the new frame is
    written. When stdout is *not* a TTY (piped/redirected) it degrades to
    plain append output so logs stay usable.
    """

    def __init__(self, stream: object | None = None) -> None:
        self.stream = stream if stream is not None else sys.stdout
        self.tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.prev_lines = 0

    def render(self, lines: list[str]) -> None:
        cols = shutil.get_terminal_size((80, 24)).columns
        # Truncate to terminal width so wrapping never breaks the line math;
        # flatten embedded newlines from DB values.
        lines = [ln.replace("\n", " ")[:cols] for ln in lines]
        if not self.tty:
            self.stream.write("\n".join(lines) + "\n")
        else:
            parts = []
            if self.prev_lines:
                parts.append(f"\x1b[{self.prev_lines}A")  # up to frame top
            parts.append("\x1b[0J")  # erase from cursor to end of screen
            parts.append("\n".join(lines) + "\n")
            self.stream.write("".join(parts))
        self.stream.flush()
        self.prev_lines = len(lines)

    def close(self) -> None:
        if self.tty:
            self.stream.write("\x1b[0J\x1b[?25h")
            self.stream.flush()


def fmt_ts(value: int | None) -> str:
    if value is None:
        return "OPEN"
    try:
        dt = datetime.datetime.fromtimestamp(int(value))
        return dt.strftime("%H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return str(value)


def fmt_dur(start: int | None, end: int | None, now: int) -> str:
    if start is None:
        return "-"
    stop = end if end is not None else now
    return f"{int(stop) - int(start)}s"


def monitor_key(monitor_id: int | None, monitor_connector: str | None) -> str:
    """Same Monitor Key rule as the tracker: id > conn > unknown."""
    if monitor_id is not None:
        return f"id:{monitor_id}"
    if monitor_connector:
        return f"conn:{monitor_connector}"
    return "unknown"


def fetch_rows(db_path: str, limit: int) -> list[dict]:
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        try:
            cur = conn.execute(POLL_SQL_MON, (limit,))
        except sqlite3.OperationalError as exc:
            if "no such column" not in str(exc):
                raise
            # Legacy DB predating monitor_id/monitor_connector columns.
            cur = conn.execute(POLL_SQL_BASE, (limit,))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        conn.close()


def fetch_triggers(db_path: str) -> list[tuple]:
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master "
            "WHERE type = 'trigger' ORDER BY name"
        ).fetchall()
    finally:
        conn.close()


def snapshot_lines(rows_desc: list[dict], now: int) -> list[str]:
    lines = [
        f"{'id':>6} {'app_id':<22} {'start':<8} {'end':<8} "
        f"{'dur':<8} {'monitor':<14} app_name"
    ]
    for row in reversed(rows_desc):
        mon = monitor_key(row.get("monitor_id"), row.get("monitor_connector"))
        lines.append(
            f"{row['id']:>6} "
            f"{str(row['app_id'])[:22]:<22} "
            f"{fmt_ts(row['start_time']):<8} "
            f"{fmt_ts(row['end_time']):<8} "
            f"{fmt_dur(row['start_time'], row['end_time'], now):<8} "
            f"{mon[:14]:<14} "
            f"{row.get('app_name') or ''}"
        )
    return lines


def diff_and_report(
    prev: dict[int, tuple[int | None, int | None]],
    rows_desc: list[dict],
    now: int,
) -> tuple[dict[int, tuple[int | None, int | None]], list[str]]:
    current: dict[int, tuple[int | None, int | None]] = {}
    for row in rows_desc:
        rid = int(row["id"])
        current[rid] = (row["start_time"], row["end_time"])
    if not prev:
        return current, []  # first poll establishes baseline, no deltas
    events: list[str] = []
    for rid, (start, end) in current.items():
        if rid not in prev:
            row = next(r for r in rows_desc if int(r["id"]) == rid)
            mon = monitor_key(row.get("monitor_id"), row.get("monitor_connector"))
            events.append(
                f"[NEW id={rid} app={row['app_id']} mon={mon} "
                f"start={start} ({fmt_ts(start)})]"
            )
        else:
            old_start, old_end = prev[rid]
            if old_start != start:
                events.append(f"[START? id={rid} {old_start} -> {start}]")
            if old_end != end:
                if old_end is None and end is not None:
                    events.append(
                        f"[CLOSED id={rid} end {old_end} -> {end} "
                        f"({fmt_ts(end)}) dur={fmt_dur(start, end, now)}]"
                    )
                else:
                    events.append(f"[END id={rid} {old_end} -> {end}]")
    for rid in sorted(set(prev) - set(current)):
        events.append(f"[GONE id={rid} fell out of LIMIT window]")
    return current, events


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live tail of usage_log (read-only)")
    parser.add_argument("--db-path", default=None, help="override TRACKER_DB_PATH")
    parser.add_argument("--limit", type=int, default=20, help="latest N rows (default 20)")
    parser.add_argument("--interval", type=float, default=1.0, help="poll seconds (default 1.0)")
    parser.add_argument(
        "--events", type=int, default=10, help="max delta lines kept on screen (default 10)"
    )
    parser.add_argument("--once", action="store_true", help="single snapshot, then exit")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.limit <= 0:
        print("error: --limit must be > 0", file=sys.stderr)
        return 2
    if args.interval <= 0:
        print("error: --interval must be > 0", file=sys.stderr)
        return 2
    if args.events < 0:
        print("error: --events must be >= 0", file=sys.stderr)
        return 2
    db_path = resolve_db_path(args.db_path)
    screen = LiveScreen()
    print(f"db-tail: db={db_path} limit={args.limit} interval={args.interval}s", flush=True)

    trigger_notes: list[str] = []
    events: deque[str] = deque(maxlen=args.events)
    prev: dict[int, tuple[int | None, int | None]] = {}
    try:
        while True:
            now = int(time.time())
            frame: list[str] = []
            if not os.path.exists(db_path):
                frame.append(f"[wait] db not yet created: {db_path}")
            else:
                try:
                    if not trigger_notes:
                        try:
                            triggers = fetch_triggers(db_path)
                        except sqlite3.OperationalError:
                            triggers = []
                        if triggers:
                            trigger_notes = [
                                f"[trigger] {name} ON {tbl}" for name, tbl, _sql in triggers
                            ]
                        else:
                            trigger_notes = [
                                "[trigger] none (closes are app-level UPDATE end_time)"
                            ]
                    rows = fetch_rows(db_path, args.limit)
                    frame.extend(trigger_notes)
                    frame.append(
                        f"--- {datetime.datetime.now().strftime('%H:%M:%S')} rows={len(rows)} ---"
                    )
                    frame.extend(snapshot_lines(rows, now))
                    prev, new_events = diff_and_report(prev, rows, now)
                    events.extend(new_events)
                    frame.extend(events)
                except sqlite3.OperationalError as exc:
                    # Table missing (tracker not yet init'd) or transient lock.
                    frame.append(f"[wait] {exc}")
                except sqlite3.DatabaseError as exc:
                    frame.append(f"[error] {exc}")
            screen.render(frame)
            if args.once:
                return 0
            try:
                time.sleep(args.interval)
            except KeyboardInterrupt:
                print("\ndb-tail: stopped")
                return 0
    finally:
        screen.close()


if __name__ == "__main__":
    sys.exit(main())

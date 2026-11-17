"""Storage seam for the collector (OQ-1, option (a)).

One interface, two implementations, chosen by the mode probe:

- :class:`SqliteStore` — today's behaviour, unchanged: the write
  methods delegate to the tracker's own functions through ``api`` (the
  tracker module), and the four bookkeeping reads run the tracker's
  own SELECTs. Local mode keeps its Python SQL, and the indirection
  keeps the test suite's module patches working.
- :class:`IpcStore` — managed mode: every operation marshals into a
  whitelisted ``activity.*`` request over the daemon's Unix socket
  (newline-delimited JSON), executed against the peer uid's store.
  Whitelisted ops, not SQL forwarding (§15.1 sub-decision a-i).

Both implementations return the same Python-native values — tuples for
the sweeps, dicts with the instance's own keys for ``ensure_instance``
— so the collector cannot tell them apart; a parity test pins that
contract.

:func:`is_ipc` is the mode probe: the socket answering ``ping``
selects IPC, otherwise local — the same rule the client uses. In IPC
mode the tracker never touches its home directory: schema and
directories are the daemon's job (``init_db`` is skipped).
"""

from __future__ import annotations

import json
import logging
import os
import socket
import uuid

logger = logging.getLogger("timecraft-tracker")

#: The daemon's Unix socket; overridable like ``TRACKER_DB_PATH``.
SOCKET_PATH = os.environ.get("TRACKER_SOCKET_PATH", "/run/timecraft/timecraft.sock")

PROTOCOL_VERSION = 1

#: Per-operation timeout: a busy daemon must not stall a poll tick
#: indefinitely, and a dead one must not hang startup.
CALL_TIMEOUT = 5.0
#: The probe runs during startup, so it fails fast.
PROBE_TIMEOUT = 1.0


class StoreUnavailable(RuntimeError):
    """The daemon could not answer an operation.

    Raised by :class:`IpcStore` on transport, protocol or refusal
    failures — the same propagation a ``sqlite3`` error has in local
    mode: the caller (and the unit's restart policy) decides what a
    missing store means, the seam does not swallow it.
    """


def _request(socket_path: str, action: str, params: dict, timeout: float = CALL_TIMEOUT):
    """One newline-delimited JSON round trip; returns the ``result``.

    Each call is its own connection: no session state to keep alive,
    nothing to reconnect when the daemon restarts, and the peer uid the
    daemon sees is always the tracker's own.
    """
    frame = (
        json.dumps(
            {
                "v": PROTOCOL_VERSION,
                "id": uuid.uuid4().hex,
                "action": action,
                "params": params,
            }
        )
        + "\n"
    ).encode()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(socket_path)
            sock.sendall(frame)
            with sock.makefile("rb") as reader:
                line = reader.readline()
    except OSError as error:
        raise StoreUnavailable(f"{action}: {error}") from error
    if not line:
        raise StoreUnavailable(f"{action}: daemon closed the connection")
    try:
        response = json.loads(line)
    except ValueError as error:
        raise StoreUnavailable(f"{action}: unparseable response") from error
    if not isinstance(response, dict) or not response.get("ok"):
        error = (response or {}).get("error") or {}
        raise StoreUnavailable(
            f"{action}: refused ({error.get('code')}: {error.get('message')})"
        )
    return response.get("result")


def is_ipc(socket_path: str = SOCKET_PATH, timeout: float = PROBE_TIMEOUT) -> bool:
    """Mode probe: the socket answering ``ping`` selects IPC, else local."""
    try:
        result = _request(socket_path, "ping", {}, timeout=timeout)
    except StoreUnavailable:
        return False
    return result == {"pong": True}


class SqliteStore:
    """Local mode: today's functions and SELECTs, behind the seam."""

    def __init__(self, conn, api):
        self.conn = conn
        self._api = api

    # ── Writes: the tracker's own functions, unchanged ────────────────

    def ensure_instance(
        self,
        app_id,
        app_name,
        pid,
        executable_path,
        sandbox_type,
        proc_start_time,
        now,
        username=None,
    ) -> dict:
        return self._api.ensure_instance(
            self.conn, app_id, app_name, pid, executable_path, sandbox_type,
            proc_start_time, now, username,
        )

    def touch_instance(self, instance_id: int, now: int) -> None:
        self._api.touch_instance(self.conn, int(instance_id), int(now))

    def close_instance(self, instance_id: int, now: int, reason: str) -> None:
        self._api.close_instance(self.conn, int(instance_id), int(now), reason)

    def append_focus_event(
        self,
        usage_log_id,
        app_name,
        monitor_id,
        monitor_connector,
        monitor_key,
        kind,
        focus_time,
        window_id=None,
    ) -> int:
        return self._api.append_focus_event(
            self.conn, usage_log_id, app_name, monitor_id, monitor_connector,
            monitor_key, kind, focus_time, window_id,
        )

    # ── The four bookkeeping reads (the sweeps' own SELECTs) ──────────

    def open_instances(self) -> list[tuple]:
        """Every open row as ``(id, pid, executable_path, proc_start_time)``."""
        rows = self.conn.execute(
            "SELECT id, pid, executable_path, proc_start_time FROM usage_log"
            " WHERE is_closed = 0"
        ).fetchall()
        return [tuple(row) for row in rows]

    def stream_tip(self, monitor_key: str):
        """Latest ``(kind, focus_time)`` for one stream, or ``None``."""
        row = self.conn.execute(
            "SELECT kind, focus_time FROM focus_events WHERE monitor_key = ?"
            " ORDER BY focus_time DESC, id DESC LIMIT 1",
            (monitor_key,),
        ).fetchone()
        return None if row is None else (row[0], int(row[1]))

    def monitor_keys(self) -> list[str]:
        """Every distinct stream key, unsorted as the tracker read it."""
        rows = self.conn.execute(
            "SELECT monitor_key FROM focus_events GROUP BY monitor_key"
        ).fetchall()
        return [row[0] for row in rows]

    def instance_find(self, pid, proc_start_time):
        """The snapshot probe's identity lookup: row id or ``None``.

        The predicate is the tracker's own, quirk included: a closed
        row still matches when the looked-up start is 0.
        """
        row = self.conn.execute(
            "SELECT id FROM usage_log"
            " WHERE pid = ? AND proc_start_time = ?"
            " AND (is_closed = 0 OR proc_start_time = 0)",
            (pid, int(proc_start_time)),
        ).fetchone()
        return None if row is None else int(row[0])

    def close(self) -> None:
        self.conn.close()


class IpcStore:
    """Managed mode: each operation is a whitelisted ``activity.*`` op."""

    def __init__(self, socket_path: str = SOCKET_PATH, timeout: float = CALL_TIMEOUT):
        self.socket_path = socket_path
        self.timeout = timeout

    def _call(self, action: str, params: dict):
        return _request(self.socket_path, action, params, timeout=self.timeout)

    # ── Writes ────────────────────────────────────────────────────────

    def ensure_instance(
        self,
        app_id,
        app_name,
        pid,
        executable_path,
        sandbox_type,
        proc_start_time,
        now,
        username=None,
    ) -> dict:
        # ``start_time`` is the daemon's field name for the same value
        # the local function stamps as ``start_time`` on insert.
        return self._call(
            "activity.instance_ensure",
            {
                "app_id": app_id,
                "app_name": app_name,
                "pid": pid,
                "executable_path": executable_path,
                "sandbox_type": sandbox_type,
                "proc_start_time": int(proc_start_time),
                "start_time": int(now),
                "username": username,
            },
        )

    def touch_instance(self, instance_id: int, now: int) -> None:
        self._call(
            "activity.instance_touch",
            {"instance_id": int(instance_id), "last_seen": int(now)},
        )

    def close_instance(self, instance_id: int, now: int, reason: str) -> None:
        self._call(
            "activity.instance_close",
            {
                "instance_id": int(instance_id),
                "last_seen": int(now),
                "reason": reason,
            },
        )

    def append_focus_event(
        self,
        usage_log_id,
        app_name,
        monitor_id,
        monitor_connector,
        monitor_key,
        kind,
        focus_time,
        window_id=None,
    ) -> int:
        result = self._call(
            "activity.focus_append",
            {
                "usage_log_id": usage_log_id,
                "app_name": app_name,
                "window_id": window_id,
                "monitor_id": monitor_id,
                "monitor_connector": monitor_connector,
                "monitor_key": monitor_key,
                "kind": kind,
                "focus_time": int(focus_time),
            },
        )
        return int(result["event_id"])

    # ── The four bookkeeping reads ────────────────────────────────────

    def open_instances(self) -> list[tuple]:
        result = self._call("activity.open_instances", {})
        return [
            (
                int(row["instance_id"]),
                row["pid"],
                row["executable_path"],
                int(row["proc_start_time"]),
            )
            for row in result["instances"]
        ]

    def stream_tip(self, monitor_key: str):
        result = self._call("activity.stream_tip", {"monitor_key": monitor_key})
        tip = result.get("tip")
        if tip is None:
            return None
        return (tip["kind"], int(tip["focus_time"]))

    def monitor_keys(self) -> list[str]:
        result = self._call("activity.monitor_keys", {})
        return list(result["keys"])

    def instance_find(self, pid, proc_start_time):
        result = self._call(
            "activity.instance_find",
            {"pid": int(pid), "proc_start_time": int(proc_start_time)},
        )
        instance_id = result.get("instance_id")
        return None if instance_id is None else int(instance_id)

    def close(self) -> None:
        # Connections are per call; there is nothing to release.
        return None

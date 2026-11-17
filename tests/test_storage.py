"""Storage seam tests (OQ-1): local behaviour, the IPC wire, the probe.

``SqliteStore`` is exercised against a real temp database; ``IpcStore``
against a fake daemon — a thread accepting newline-JSON frames — so the
wire contract (action names, field names, per-field units) is pinned
without a running daemon. Both must return identical Python-native
values: that equivalence is what lets the collector run on either.
"""

import json
import os
import socket
import threading

import pytest

import storage


@pytest.fixture()
def store(tracker_module, conn):
    return tracker_module.SqliteStore(conn, api=tracker_module)


class FakeDaemon:
    """Newline-JSON daemon stand-in: dispatches on action, records requests."""

    def __init__(self, path, results):
        self.path = path
        self.results = results  # action -> callable(params) -> result
        self.requests = []
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(path)
        self._sock.listen(8)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn:
                line = b""
                while not line.endswith(b"\n"):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    line += chunk
                if not line:
                    continue
                request = json.loads(line)
                self.requests.append(request)
                handler = self.results.get(request.get("action"))
                if handler is None:
                    response = {
                        "v": 1, "id": request["id"], "ok": False,
                        "error": {"code": 4, "message": "unsupported"},
                    }
                else:
                    response = {
                        "v": 1, "id": request["id"], "ok": True,
                        "result": handler(request.get("params") or {}),
                    }
                conn.sendall((json.dumps(response) + "\n").encode())

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass


@pytest.fixture()
def fake_daemon(tmp_path):
    path = str(tmp_path / "timecraft.sock")
    handlers = {
        "ping": lambda p: {"pong": True},
        "activity.instance_ensure": lambda p: {
            "instance_id": 7, "app_id": p["app_id"], "app_name": p.get("app_name"),
            "start_time": p["start_time"], "executable_path": p.get("executable_path"),
            "sandbox_type": p.get("sandbox_type"), "pid": p.get("pid"),
            "proc_start_time": p["proc_start_time"],
        },
        "activity.instance_touch": lambda p: {"updated": True},
        "activity.instance_close": lambda p: {"updated": True},
        "activity.focus_append": lambda p: {"event_id": 42},
        "activity.open_instances": lambda p: {
            "instances": [
                {"instance_id": 7, "pid": os.getpid(), "executable_path": "/usr/bin/x",
                 "proc_start_time": 111},
                {"instance_id": 8, "pid": None, "executable_path": None,
                 "proc_start_time": 0},
            ]
        },
        "activity.stream_tip": lambda p: {
            "tip": (
                None if p["monitor_key"] == "eDP-1"
                else {"kind": "unfocused", "focus_time": 1_794_657_661_000}
            )
        },
        "activity.monitor_keys": lambda p: {"keys": ["DP-1", "HDMI-A-1"]},
        "activity.instance_find": lambda p: (
            {"instance_id": 7}
            if p["pid"] == 4321 and p["proc_start_time"] == 99
            else {"instance_id": None}
        ),
    }
    daemon = FakeDaemon(path, handlers)
    yield daemon
    daemon.close()


# ── SqliteStore: today's behaviour behind the seam ────────────────────


def test_sqlite_store_round_trips_the_collector_surface(store, conn):
    inst = store.ensure_instance(
        "org.test.App", "App", 4321, "/usr/bin/app", "native", 99, 1_794_657_600,
        "tester",
    )
    assert inst["instance_id"] > 0
    assert inst["proc_start_time"] == 99

    store.touch_instance(inst["instance_id"], 1_794_657_660)
    store.append_focus_event(
        inst["instance_id"], "App", 1, "DP-1", "DP-1", "focus", 1_794_657_660_000, 7
    )

    open_rows = store.open_instances()
    assert [(r[1], r[3]) for r in open_rows] == [(4321, 99)]
    assert store.stream_tip("DP-1") == ("focus", 1_794_657_660_000)
    assert store.stream_tip("eDP-1") is None
    assert store.monitor_keys() == ["DP-1"]
    assert store.instance_find(4321, 99) == inst["instance_id"]
    assert store.instance_find(4321, 100) is None

    store.close_instance(inst["instance_id"], 1_794_657_700, "pid-dead")
    assert store.open_instances() == []
    assert store.instance_find(4321, 99) is None, "a closed row with a real start is gone"

    # The probe's quirk: start 0 matches a closed row too.
    degenerate = store.ensure_instance(
        "org.test.Deg", None, 7777, None, "native", 0, 1_794_657_600, "tester"
    )
    store.close_instance(degenerate["instance_id"], 1_794_657_700, "pid-dead")
    assert store.instance_find(7777, 0) == degenerate["instance_id"]


def test_sqlite_store_patches_reach_the_module_functions(
    tracker_module, conn, monkeypatch
):
    """The api indirection keeps the suite's module patches working."""
    writes = []
    monkeypatch.setattr(
        tracker_module, "touch_instance", lambda *a, **k: writes.append(a)
    )
    tracker_module.SqliteStore(conn, api=tracker_module).touch_instance(3, 4)
    assert len(writes) == 1
    assert writes[0][1:] == (3, 4)


# ── IpcStore: the wire contract ───────────────────────────────────────


def test_ipc_store_marshals_ops_and_normalises_results(tmp_path, fake_daemon):
    store = storage.IpcStore(fake_daemon.path)

    inst = store.ensure_instance(
        "org.test.App", "App", 4321, "/usr/bin/app", "native", 99, 1_794_657_600,
        "tester",
    )
    assert inst == {
        "instance_id": 7, "app_id": "org.test.App", "app_name": "App",
        "start_time": 1_794_657_600, "executable_path": "/usr/bin/app",
        "sandbox_type": "native", "pid": 4321, "proc_start_time": 99,
    }, "the daemon's InstanceView is the local dict, key for key"

    store.touch_instance(7, 1_794_657_660)
    store.close_instance(7, 1_794_657_700, "pid-dead")
    event_id = store.append_focus_event(
        7, "App", 1, "DP-1", "DP-1", "focus", 1_794_657_660_000, 7
    )
    assert event_id == 42

    # The reads return exactly the local store's Python-native shapes.
    assert store.open_instances() == [(7, os.getpid(), "/usr/bin/x", 111), (8, None, None, 0)]
    assert store.stream_tip("DP-1") == ("unfocused", 1_794_657_661_000)
    assert store.stream_tip("eDP-1") is None
    assert store.monitor_keys() == ["DP-1", "HDMI-A-1"]
    assert store.instance_find(4321, 99) == 7
    assert store.instance_find(4321, 100) is None
    store.close()

    by_action = {}
    for request in fake_daemon.requests:
        by_action.setdefault(request["action"], []).append(request["params"])
    assert set(by_action) == {
        "activity.instance_ensure", "activity.instance_touch",
        "activity.instance_close", "activity.focus_append",
        "activity.open_instances", "activity.stream_tip",
        "activity.monitor_keys", "activity.instance_find",
    }
    # Per-field units: usage_log times are epoch seconds, focus_time ms.
    ensure = by_action["activity.instance_ensure"][0]
    assert ensure["start_time"] == 1_794_657_600 and ensure["proc_start_time"] == 99
    touch = by_action["activity.instance_touch"][0]
    assert touch["last_seen"] == 1_794_657_660
    focus = by_action["activity.focus_append"][0]
    assert focus["focus_time"] == 1_794_657_660_000 and focus["window_id"] == 7
    assert by_action["activity.stream_tip"][0] == {"monitor_key": "DP-1"}
    assert by_action["activity.instance_find"][0] == {"pid": 4321, "proc_start_time": 99}
    assert all(request["v"] == 1 for request in fake_daemon.requests)
    assert len({request["id"] for request in fake_daemon.requests}) == len(
        fake_daemon.requests
    ), "every request carries its own id"


def test_collector_runs_against_the_ipc_store(tmp_path, fake_daemon, tracker_module):
    """The migrated call sites: a collector whose every storage call is a wire op."""
    store = storage.IpcStore(fake_daemon.path)
    collector = tracker_module.SessionCollector(store, username="tester")

    collector.observe(
        "org.test.App", "App", os.getpid(), None, "native", 0, "HDMI-1",
        now=1_794_657_660_000,
    )
    assert collector.active_focus, "the bookkeeping kept its in-memory state"
    collector.heartbeat(1_794_657_670_000)
    collector.reap_dead_pids(now=1_794_657_670_000)

    actions = [request["action"] for request in fake_daemon.requests]
    assert "activity.instance_ensure" in actions
    assert "activity.focus_append" in actions
    assert "activity.open_instances" in actions
    assert "activity.instance_touch" in actions
    assert "activity.instance_close" in actions, (
        "the sweep closed the canned-dead row over the wire"
    )


# ── The mode probe ────────────────────────────────────────────────────


def test_probe_selects_ipc_only_for_a_socket_that_answers_ping(
    tmp_path, fake_daemon, tracker_module
):
    assert tracker_module.is_ipc(fake_daemon.path) is True
    assert tracker_module.is_ipc(str(tmp_path / "absent.sock")) is False


def test_ipc_failures_surface_as_store_unavailable(tmp_path, tracker_module):
    with pytest.raises(storage.StoreUnavailable):
        storage.IpcStore(str(tmp_path / "absent.sock")).open_instances()

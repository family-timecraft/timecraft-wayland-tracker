#!/usr/bin/env python3
"""NFR-1 resource-budget demonstrator: stress peak RSS + stable-mode CPU.

Runs the tracker twice-worth of evidence in one headless child process and
judges it against the NFR-1 budgets from ``docs/configuration.md``:

1. **Stress peak RSS** — a clean interpreter imports the tracker, pushes
   ``--stress-count`` observations through ``SessionCollector`` (the same
   scenario as ``tests/test_collector.py::test_rss_under_30mb_after_stress``)
   and reports the kernel high-water mark ``VmHWM`` from
   ``/proc/self/status``. Budget: ``< 30 MB``. ``resource.getrusage()`` is
   deliberately not used: ``ru_maxrss`` is unreliable in containers.
2. **Stable-mode CPU** — the child then enters the *real* ``main()`` loop
   (GLib driver when PyGObject is present, poll-only otherwise) against a
   scripted fake D-Bus desktop, and the parent averages the child's
   ``/proc/<pid>/stat`` ``utime+stime`` delta over the measurement window
   after a warm-up. Budget: ``< 0.5 %``.
3. **Daemon peak RSS** — the same run's peak footprint including the GLib
   runtime, *reported but not asserted*: the NFR-1 gate is the stress probe
   (see docs/configuration.md), while ``load_glib()`` adds ~11 MB of shared
   libraries a poll-only run never pays.

Stdlib only, no display server, no GNOME, no ``systemd``. Exit status:
0 = budgets met, 1 = budget breached, 2 = run error (child died, no SIGTERM
shutdown, ...). ``--json`` emits one machine-readable document instead.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRACKER_PATH = os.path.join(REPO_ROOT, "wayland-usage-tracker.py")

# NFR-1 budgets (docs/configuration.md § Resource budgets)
DEFAULT_MAX_RSS_MB = 30.0
DEFAULT_MAX_CPU_PERCENT = 0.5

# Scenario defaults: long enough to be credible, short enough to be usable.
DEFAULT_WARMUP = 5.0          # s inside the loop before the window starts
DEFAULT_WINDOW = 30.0         # s of CPU measurement in stable mode
DEFAULT_STRESS_COUNT = 2000   # observations in the stress phase
DEFAULT_SAMPLE_INTERVAL = 1.0  # s between peak-RSS samples
DEFAULT_STARTUP_TIMEOUT = 60.0  # s to wait for the child's ready marker

CLK_TCK = os.sysconf("SC_CLK_TCK")


class BudgetError(RuntimeError):
    """The run produced no usable measurement (never a budget verdict)."""


# === /proc probes ===========================================================


def read_status_kb(pid: int) -> dict[str, int] | None:
    """``VmRSS``/``VmHWM`` in kB, or None once the process is gone."""
    values: dict[str, int] = {}
    try:
        with open(f"/proc/{pid}/status", encoding="ascii") as handle:
            for line in handle:
                key, sep, rest = line.partition(":")
                if sep and key in ("VmRSS", "VmHWM"):
                    values[key] = int(rest.split()[0])
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    return values


def read_cpu_ticks(pid: int) -> int:
    """``utime+stime`` in clock ticks; the comm field may contain spaces."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            data = handle.read()
    except (FileNotFoundError, ProcessLookupError) as exc:  # pragma: no cover
        raise BudgetError(f"process {pid} vanished before it could be measured") from exc
    fields = data.rsplit(")", 1)[1].split()
    # After the ')' the first field is state (field 3): utime is field 14,
    # stime field 15 -> indexes 11 and 12.
    return int(fields[11]) + int(fields[12])


def last_json_line(text: str) -> dict | None:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def stderr_tail(path: str, limit: int = 2000) -> str:
    try:
        with open(path, "rb") as handle:
            return handle.read().decode(errors="replace")[-limit:]
    except OSError:
        return ""


# === child: stress phase, then the real main loop ===========================


def load_tracker():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "wayland_usage_tracker", TRACKER_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["wayland_usage_tracker"] = module
    spec.loader.exec_module(module)
    return module


def run_child(args: argparse.Namespace) -> int:
    """Stress the collector, then block in the real daemon loop."""
    tracker = load_tracker()
    # Import *after* the tracker: tests.fake_dbus is pytest-free by design,
    # so this process stays a faithful stand-in for the installed service.
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)
    from tests.fake_dbus import FakeBus, FakeDbusModule, default_state

    fake = FakeBus(default_state())
    tracker._session_bus = lambda: fake
    tracker._system_bus = lambda: fake
    tracker.dbus = FakeDbusModule()

    # --- phase 1: stress (NFR-1's peak-RSS probe) -------------------------
    stress_db = os.path.join(args.workdir, "stress.db")
    tracker.init_db(stress_db)
    conn = tracker.open_db(stress_db)
    collector = tracker.SessionCollector(conn, username="budget-probe")
    ts = 3_000_000_000_000
    for i in range(args.stress_count):
        collector.observe(
            f"app.{i % 5}", "t", 100000 + i, None, "native", 0, "HDMI-1",
            now=ts + i,
        )
    rows = conn.execute("SELECT COUNT(*) FROM usage_log").fetchone()[0]
    conn.close()
    status = read_status_kb(os.getpid()) or {}
    ready = {
        "phase": "ready",
        "stress_peak_rss_kb": status.get("VmHWM", 0),
        "stress_rows": rows,
    }
    with open(os.path.join(args.workdir, "ready.json"), "w") as handle:
        json.dump(ready, handle)
    print(json.dumps(ready), flush=True)

    # --- phase 2: the real service in stable mode -------------------------
    argv = ["--dev", "--log-level", args.log_level]
    if args.poll_interval is not None:
        argv += ["--poll-interval", str(args.poll_interval)]
    rc = tracker.main(argv)
    final = read_status_kb(os.getpid()) or {}
    print(
        json.dumps(
            {
                "phase": "done",
                "rc": rc,
                "peak_rss_kb": final.get("VmHWM", 0),
                "driver": "glib" if tracker.GLib else "blocking",
            }
        ),
        flush=True,
    )
    return int(rc)


# === parent: sample the child, judge the budgets ============================


def spawn_child(args: argparse.Namespace, workdir: str, log_path: str):
    argv = [
        sys.executable,
        os.path.abspath(__file__),
        "--_child",
        "--workdir", workdir,
        "--stress-count", str(args.stress_count),
        "--log-level", args.log_level,
    ]
    if args.poll_interval is not None:
        argv += ["--poll-interval", str(args.poll_interval)]
    log_handle = open(log_path, "wb")
    try:
        child = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=log_handle,
            text=True, cwd=REPO_ROOT,
        )
    finally:
        log_handle.close()
    return child


def sample_peak(pid: int, peak: int) -> int:
    status = read_status_kb(pid)
    if status is None:
        return peak
    return max(peak, int(status.get("VmHWM", 0)))


def run_parent(args: argparse.Namespace) -> dict:
    """Measure the child; raises BudgetError when no verdict is possible."""
    workdir = tempfile.mkdtemp(prefix="timecraft-budget-")
    ready_path = os.path.join(workdir, "ready.json")
    log_path = os.path.join(workdir, "child.log")
    child = None
    try:
        child = spawn_child(args, workdir, log_path)

        # 1. Wait for the stress phase to finish and the loop to be entered.
        deadline = time.monotonic() + args.startup_timeout
        while not os.path.exists(ready_path):
            if child.poll() is not None:
                out, _ = child.communicate()
                raise BudgetError(
                    f"child exited with rc={child.returncode} before the stress"
                    f" phase finished\nstdout: {out.strip()[-500:]}"
                )
            if time.monotonic() > deadline:
                raise BudgetError(
                    f"child did not report ready within {args.startup_timeout:g} s"
                )
            time.sleep(0.05)
        with open(ready_path) as handle:
            ready = json.load(handle)

        # 2. Warm-up inside the loop: imports, first polls and heartbeat are
        #    transient costs, NFR-1's budget is steady state.
        peak = 0
        warmup_end = time.monotonic() + args.warmup
        while time.monotonic() < warmup_end:
            if child.poll() is not None:
                raise BudgetError(
                    f"child exited with rc={child.returncode} during warm-up"
                )
            peak = sample_peak(child.pid, peak)
            time.sleep(0.25)

        # 3. Measurement window: mean CPU = delta(ticks) / delta(wall).
        ticks_before = read_cpu_ticks(child.pid)
        wall_before = time.monotonic()
        window_end = wall_before + args.window
        while time.monotonic() < window_end:
            if child.poll() is not None:
                raise BudgetError(
                    f"child exited with rc={child.returncode} during the"
                    " measurement window"
                )
            peak = sample_peak(child.pid, peak)
            time.sleep(args.sample_interval)
        ticks_after = read_cpu_ticks(child.pid)
        wall_after = time.monotonic()
        cpu_percent = (
            (ticks_after - ticks_before) / CLK_TCK / (wall_after - wall_before) * 100
        )

        # 4. Graceful stop: the daemon must also shut down cleanly.
        child.send_signal(signal.SIGTERM)
        try:
            out, _ = child.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            raise BudgetError("child ignored SIGTERM for 30 s") from None
        summary = last_json_line(out or "")
        if summary is None or summary.get("phase") != "done":
            raise BudgetError(
                f"child produced no shutdown summary (rc={child.returncode})\n"
                f"stdout: {(out or '').strip()[-500:]}"
            )
        if summary.get("rc") != 0:
            raise BudgetError(f"tracker main() returned {summary.get('rc')}")

        peak = max(peak, int(summary.get("peak_rss_kb", 0)))
        return {
            "driver": summary.get("driver"),
            "stress_peak_rss_kb": int(ready.get("stress_peak_rss_kb", 0)),
            "stress_rows": int(ready.get("stress_rows", 0)),
            "daemon_peak_rss_kb": peak,
            "cpu_percent": round(cpu_percent, 4),
            "warmup_s": round(args.warmup, 2),
            "window_s": round(wall_after - wall_before, 2),
            "poll_interval_s": args.poll_interval,
            "stress_count": args.stress_count,
        }
    except BudgetError as exc:
        return {
            "status": "error",
            "error": str(exc),
            "stderr_tail": stderr_tail(log_path),
        }
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)


def evaluate(measured: dict, args: argparse.Namespace) -> dict:
    """Attach the NFR-1 budget checks and the overall verdict."""
    max_rss_kb = int(args.max_rss_mb * 1024)
    stress_rss = measured["stress_peak_rss_kb"]
    cpu = measured["cpu_percent"]
    checks = [
        {
            "name": "stress_peak_rss",
            "label": "stress peak RSS",
            "value_kb": stress_rss,
            "limit_kb": max_rss_kb,
            "ok": stress_rss < max_rss_kb,
        },
        {
            "name": "stable_cpu_percent",
            "label": "stable-mode CPU (mean)",
            "value_percent": cpu,
            "limit_percent": args.max_cpu_percent,
            "ok": cpu < args.max_cpu_percent,
        },
    ]
    return {
        **measured,
        "checks": checks,
        "status": "pass" if all(c["ok"] for c in checks) else "fail",
        "budgets": {"max_rss_mb": args.max_rss_mb,
                    "max_cpu_percent": args.max_cpu_percent},
        # Reported, never asserted: the NFR-1 gate is the stress probe, the
        # GLib runtime is a shared-library cost (see module docstring).
        "daemon_peak_rss_note": "informational: full main loop incl. GLib runtime",
    }


def mb(kb: int) -> str:
    return f"{kb / 1024:.2f} MB"


def format_human(result: dict) -> str:
    checks = {c["name"]: c for c in result["checks"]}
    rss = checks["stress_peak_rss"]
    cpu = checks["stable_cpu_percent"]
    lines = [
        "NFR-1 resource budget - timecraft-wayland-tracker",
        f"  driver              {result['driver']}",
        f"  stress peak RSS     {mb(rss['value_kb'])} < "
        f"{result['budgets']['max_rss_mb']:.0f} MB          "
        f"{'PASS' if rss['ok'] else 'FAIL'}"
        f"   ({result['stress_count']} observations, VmHWM,"
        f" {result['stress_rows']} rows written)",
        f"  stable-mode CPU     {cpu['value_percent']:.4f} % < "
        f"{result['budgets']['max_cpu_percent']} %        "
        f"{'PASS' if cpu['ok'] else 'FAIL'}"
        f"   (mean over {result['window_s']} s, warm-up {result['warmup_s']} s)",
        f"  daemon peak RSS     {mb(result['daemon_peak_rss_kb'])}          "
        f"info   ({result['daemon_peak_rss_note']})",
        f"Result: {result['status'].upper()}",
    ]
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="NFR-1 resource budget: stress peak RSS + stable-mode CPU"
    )
    parser.add_argument("--warmup", type=float, default=DEFAULT_WARMUP,
                        help=f"seconds inside the loop before measuring (default {DEFAULT_WARMUP:g})")
    parser.add_argument("--window", type=float, default=DEFAULT_WINDOW,
                        help=f"seconds of CPU measurement (default {DEFAULT_WINDOW:g})")
    parser.add_argument("--stress-count", type=int, default=DEFAULT_STRESS_COUNT,
                        help=f"observations in the stress phase (default {DEFAULT_STRESS_COUNT})")
    parser.add_argument("--max-rss-mb", type=float, default=DEFAULT_MAX_RSS_MB,
                        help="peak RSS budget in MB (default 30)")
    parser.add_argument("--max-cpu-percent", type=float, default=DEFAULT_MAX_CPU_PERCENT,
                        help="mean CPU budget in percent (default 0.5)")
    parser.add_argument("--sample-interval", type=float, default=DEFAULT_SAMPLE_INTERVAL,
                        help=f"seconds between peak-RSS samples (default {DEFAULT_SAMPLE_INTERVAL:g})")
    parser.add_argument("--startup-timeout", type=float, default=DEFAULT_STARTUP_TIMEOUT,
                        help=f"seconds to wait for the child's ready marker (default {DEFAULT_STARTUP_TIMEOUT:g})")
    parser.add_argument("--poll-interval", type=float, default=None,
                        help="tracker poll cadence (default: tracker default)")
    parser.add_argument("--log-level", type=str.upper,
                        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
                        default="WARNING", help="child log level (default WARNING)")
    parser.add_argument("--json", action="store_true",
                        help="print one JSON document instead of the report")
    parser.add_argument("--keep", action="store_true",
                        help="keep the temp workdir (child log, stress DB)")
    parser.add_argument("--_child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--workdir", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args._child:
        if not args.workdir:
            parser.error("--_child requires --workdir")
        return args
    if args.warmup < 0.5:
        parser.error("--warmup must be at least 0.5 s")
    if args.window < 1.0:
        parser.error("--window must be at least 1 s")
    if args.sample_interval <= 0:
        parser.error("--sample-interval must be greater than 0")
    if args.startup_timeout <= 0:
        parser.error("--startup-timeout must be greater than 0")
    if args.stress_count < 1:
        parser.error("--stress-count must be at least 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args._child:
        return run_child(args)
    measured = run_parent(args)
    if measured.get("status") == "error":
        if args.json:
            print(json.dumps(measured, indent=2))
        else:
            print(f"Error: {measured['error']}", file=sys.stderr)
            if measured.get("stderr_tail"):
                print(f"--- child stderr ---\n{measured['stderr_tail']}",
                      file=sys.stderr)
        return 2
    result = evaluate(measured, args)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(format_human(result))
    return 0 if result["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())

"""NFR-1 gate: resource budget (stress peak RSS + stable-mode CPU).

Runs ``tools/resource-budget.py`` rather than re-implementing the probes, so
the CLI demonstrator and the pytest gate can never drift apart: the same
stress scenario, the same ``VmHWM`` read, the same ``/proc/<pid>/stat``
average.

Short windows (1.5 s warm-up, 8 s measurement, ~5 polls at the shipped 2 s
cadence) keep the suite fast; ``tools/resource-budget.py`` run by hand uses
30 s by default for a more credible steady-state figure.
"""

import json
import os
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(REPO_ROOT, "tools", "resource-budget.py")

WARMUP_S = "1.5"
WINDOW_S = "8"
BUDGET_RSS_KB = 30 * 1024
BUDGET_CPU_PERCENT = 0.5


def run_budget(*extra) -> tuple[subprocess.CompletedProcess, dict]:
    argv = [
        sys.executable, TOOL, "--json",
        "--warmup", WARMUP_S,
        "--window", WINDOW_S,
        *extra,
    ]
    proc = subprocess.run(
        argv, capture_output=True, text=True, timeout=300, cwd=REPO_ROOT,
    )
    assert proc.stdout.strip(), (
        f"resource-budget.py produced no output (rc={proc.returncode}): "
        f"{proc.stderr[-2000:]}"
    )
    return proc, json.loads(proc.stdout)


def test_nfr1_resource_budget():
    """NFR-1: stress peak RSS < 30 MB and stable-mode CPU < 0.5 %."""
    proc, result = run_budget()

    # Failures must surface the whole measurement, not just a bare assert.
    assert result.get("status") == "pass", json.dumps(result, indent=2)
    checks = {c["name"]: c for c in result["checks"]}

    rss = checks["stress_peak_rss"]
    assert rss["value_kb"] < BUDGET_RSS_KB, (
        f"stress peak RSS {rss['value_kb']} KiB exceeds the 30 MiB budget"
    )

    cpu = checks["stable_cpu_percent"]
    assert cpu["value_percent"] < BUDGET_CPU_PERCENT, (
        f"stable-mode CPU {cpu['value_percent']} % exceeds the 0.5 % budget "
        f"(mean over {result['window_s']} s)"
    )

    assert proc.returncode == 0, proc.stderr[-2000:]
    # The stress phase really ran, and the daemon figure (informational)
    # is reported every time: VmHWM never shrinks within one process, so
    # the loop's peak can only be at least the stress peak.
    assert result["stress_rows"] == result["stress_count"]
    assert result["daemon_peak_rss_kb"] >= rss["value_kb"]
    assert result["driver"] in ("glib", "blocking")


def test_resource_budget_fails_on_an_impossible_budget():
    """Negative control: the demonstrator must be able to say FAIL."""
    proc, result = run_budget(
        "--warmup", "0.5", "--window", "1", "--max-cpu-percent", "0",
    )
    assert result["status"] == "fail", json.dumps(result, indent=2)
    assert not all(c["ok"] for c in result["checks"])
    assert proc.returncode == 1


def test_resource_budget_rejects_a_warmup_below_half_a_second():
    """CLI contract: a warm-up shorter than the import cost is a usage error."""
    proc = subprocess.run(
        [sys.executable, TOOL, "--warmup", "0.1"],
        capture_output=True, text=True, timeout=60, cwd=REPO_ROOT,
    )
    assert proc.returncode == 2
    assert "--warmup must be at least 0.5 s" in proc.stderr

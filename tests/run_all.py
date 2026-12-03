#!/usr/bin/env python3
"""Run the whole simulated-switch suite with the scenarios in parallel (they spend most of their
time waiting on the simulated 9600-baud console, so they barely use the CPU).

    python3 tests/run_all.py                    # everything, logs in a temporary folder
    python3 tests/run_all.py --logs sim-logs    # keep each scenario's console.log / script.log
    python3 tests/run_all.py --only quiet noisy

Exits non-zero if anything failed, after printing the end of the failing runs' logs.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from test_scenarios import SCENARIOS   # noqa: E402

TESTS = ["test_rerun_after_conversion", "test_convert_then_restore"]


def job(name: str, logs: str) -> tuple[str, bool, float, str]:
    t0 = time.time()
    if name == "console":
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", HERE, "-p", "test_console.py", "-v"]
    elif name in SCENARIOS:
        cmd = [sys.executable, os.path.join(HERE, "test_scenarios.py"), name, os.path.join(logs, name)]
    else:
        cmd = [sys.executable, os.path.join(HERE, "test_scenarios.py"), name]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        out, ok = p.stdout + p.stderr, p.returncode == 0
    except subprocess.TimeoutExpired as e:
        out, ok = f"TIMEOUT after 1800 s\n{e.stdout or ''}{e.stderr or ''}", False
    with open(os.path.join(logs, f"{name}.out"), "w") as f:
        f.write(out)
    return name, ok, time.time() - t0, out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--logs", help="folder for the logs (default: a temporary folder, deleted afterwards)")
    ap.add_argument("--only", nargs="+", metavar="NAME", help="console, scenario names, or test_ names")
    ap.add_argument("--jobs", type=int, default=12)
    a = ap.parse_args()
    names = a.only or ["console", *SCENARIOS, *TESTS]
    tmp = None
    if a.logs:
        os.makedirs(a.logs, exist_ok=True)
        logs = a.logs
    else:
        tmp = tempfile.TemporaryDirectory()
        logs = tmp.name
    print(f"running {len(names)} jobs: {', '.join(names)}", flush=True)
    failed = []
    with ThreadPoolExecutor(max_workers=a.jobs) as ex:
        for name, ok, secs, out in ex.map(lambda n: job(n, logs), names):
            last = [l for l in out.strip().split("\n") if l.strip()][-1:] or [""]
            print(f"{'PASS' if ok else 'FAIL'}  {name:30s} {secs:5.0f}s  {last[0][:110]}", flush=True)
            if not ok:
                failed.append((name, out))
    for name, out in failed:
        print(f"\n===== {name} =====\n{out[-4000:]}")
        log = os.path.join(logs, name, "script.log")
        if os.path.isfile(log):
            with open(log, encoding="utf-8", errors="replace") as f:
                print(f"----- {name}/script.log (end) -----\n" + "".join(f.readlines()[-40:]))
    if tmp:
        tmp.cleanup()
    print(f"\n{len(names) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

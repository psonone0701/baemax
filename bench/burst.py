"""How fast does the pool react to a sudden burst on a cold server?

    python bench/burst.py

Starts a fresh server (3 worker threads), lets it sit idle, then hits it with
many clients at once for 2 seconds. Blocking handlers need one thread per
request in flight, so the pool has to grow before the burst can be served.
"""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run  # noqa: E402

CASES = [
    ("256 clients, 50 ms wait", "app_baemax.py", "/sleep", 256),
    ("64 clients, 50 ms wait", "app_baemax.py", "/sleep", 64),
    ("500 clients, API call with 5 ms wait", "app_real_baemax.py", "/orders/7?limit=20", 500),
]


def trial(app, path, clients):
    proc = subprocess.Popen(["taskset", "-c", "0,1,2", os.path.join(run.FT, "python"), app, str(run.PORT)],
                            cwd=run.HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        run.wait_port(run.PORT)
        time.sleep(1.0)
        return run.load(path, clients, 2)
    finally:
        os.killpg(proc.pid, 15)
        proc.wait(8)
        time.sleep(0.8)


if __name__ == "__main__":
    print(f"{'burst on a cold server':38} {'rps':>7} {'p50 ms':>8} {'p90 ms':>8} {'p99 ms':>8} {'max ms':>8}")
    for label, app, path, clients in CASES:
        runs = [trial(app, path, clients) for _ in range(3)]
        runs.sort(key=lambda r: r["p99_ms"])
        r = runs[1]  # the middle one of three
        print(f"{label:38} {r['rps']:>7.0f} {r['p50_ms']:>8.1f} {r['p90_ms']:>8.1f} {r['p99_ms']:>8.1f} {r['max_ms']:>8.1f}"
              f"   (p99 of the 3 runs: {', '.join(format(x['p99_ms'], '.0f') for x in runs)})", flush=True)

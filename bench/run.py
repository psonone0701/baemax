"""Benchmark runner.

    python bench/run.py scaling     # baemax with 1, 2, 3 threads, no-GIL and GIL builds
    python bench/run.py compare     # baemax vs Flask vs FastAPI on the same 3 cores

The server is pinned to physical cores 0-2 and the load generator to core 3
(CPUs 3 and 7 on a 4-core/8-thread machine), so they do not fight for CPU.
Build the load generator first:  gcc -O2 -pthread -o bench/loadgen bench/loadgen.c
"""
import os
import re
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LOADGEN = os.path.join(HERE, "loadgen")
FT = os.path.join(ROOT, ".venv", "bin")        # free-threaded Python (3.14t)
GIL = os.path.join(ROOT, ".venv-gil", "bin")   # normal Python (3.14)
LOAD_CPUS = "3,7"
PORT = 8765


def wait_port(port, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


def load(path, conns=64, seconds=4, body=None):
    cmd = ["taskset", "-c", LOAD_CPUS, LOADGEN, "-c", str(conns), "-t", "2", "-d", str(seconds)]
    if body:
        cmd += ["-b", body]
    out = subprocess.run(cmd + [f"http://127.0.0.1:{PORT}{path}"], capture_output=True, text=True).stdout
    return {key: float(value) for key, value in re.findall(r"(\w+)=([\d.]+)", out)}


def rss_mb(pid):
    """Resident memory of a process and its children, in MB."""
    pids, queue = [], [pid]
    while queue:
        current = queue.pop()
        pids.append(current)
        found = subprocess.run(["pgrep", "-P", str(current)], capture_output=True, text=True).stdout.split()
        queue += [int(p) for p in found]
    total = 0
    for p in pids:
        try:
            with open(f"/proc/{p}/status") as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        total += int(line.split()[1])
        except OSError:
            pass
    return total / 1024


def run_server(label, cmd, cpus, tests, seconds=4):
    proc = subprocess.Popen(["taskset", "-c", cpus] + cmd, cwd=HERE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    rows = []
    try:
        if not wait_port(PORT):
            print(f"{label}: server did not start")
            return rows
        load("/", 16, 1)  # warm up
        for name, path, conns, body in tests:
            r = load(path, conns, seconds, body)
            rows.append((label, name, r))
            bad = int(r.get("errors", 0) + r.get("non2xx", 0))
            print(f"{label:32} {name:10} {r.get('rps', 0):>8.0f} rps  p50 {r.get('p50_ms', 0):7.2f} ms  "
                  f"p99 {r.get('p99_ms', 0):7.2f} ms  errors {bad}  rss {rss_mb(proc.pid):4.0f} MB", flush=True)
    finally:
        os.killpg(proc.pid, 15)
        try:
            proc.wait(8)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, 9)
        time.sleep(0.5)
    return rows


BASIC = [
    ("text", "/", 64, None),
    ("json", "/json", 64, None),
    ("params", "/users/7?q=x", 64, None),
    ("post-json", "/echo", 64, '{"name":"baemax","tags":["a","b"],"n":42}'),
    ("typed", "/items/7?notify=true", 64, '{"name":"pen","price":2.5,"tags":["a","b"]}'),
    ("cpu", "/cpu", 64, None),
]
CPU_SETS = {1: "0", 2: "0,1", 3: "0,1,2"}


def scaling():
    for label, bindir in (("3.14t no-GIL", FT), ("3.14 GIL", GIL)):
        if not os.path.exists(bindir):
            continue
        for n in (1, 2, 3):
            run_server(f"baemax {label} threads={n}",
                       [os.path.join(bindir, "python"), "app_baemax.py", str(PORT), str(n)], CPU_SETS[n], BASIC)


def compare():
    cpus = CPU_SETS[3]
    tests = BASIC + [("sleep50ms", "/sleep", 256, None)]
    run_server("baemax 3.14t (adaptive)", [os.path.join(FT, "python"), "app_baemax.py", str(PORT)], cpus, tests)
    if os.path.exists(os.path.join(GIL, "gunicorn")):
        base = [os.path.join(GIL, "gunicorn"), "-b", f"127.0.0.1:{PORT}", "--log-level", "error", "app_flask:app"]
        run_server("flask+gunicorn 3.14 3 procs", base + ["-w", "3"], cpus, tests)
        run_server("flask+gunicorn 3.14 3x32 thr", base + ["-w", "3", "--threads", "32"], cpus, tests)
    if os.path.exists(os.path.join(FT, "waitress-serve")):
        run_server("flask+waitress 3.14t 32 thr", [os.path.join(FT, "waitress-serve"), "--threads=32",
                   f"--listen=127.0.0.1:{PORT}", "app_flask:app"], cpus, tests)
    if os.path.exists(os.path.join(GIL, "uvicorn")):
        run_server("fastapi+uvicorn 3.14 3 procs", [os.path.join(GIL, "uvicorn"), "app_fastapi:app", "--workers", "3",
                   "--port", str(PORT), "--log-level", "error"], cpus, tests)


if __name__ == "__main__":
    {"scaling": scaling, "compare": compare}[sys.argv[1] if len(sys.argv) > 1 else "scaling"]()

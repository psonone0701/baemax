"""A typical API workload: little Python work, a 5 ms wait per request, many clients.

    python bench/realworld.py            # rising numbers of active clients
    python bench/realworld.py idle       # 10,000 idle connections + 200 active ones

Servers get physical cores 0-2, the load generator core 3. FastAPI runs with 3
worker processes (one per core), baemax as one process.
"""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run  # noqa: E402

PORT = run.PORT
BODY = '{"user_id":7,"item":"pen","quantity":2,"price":2.5}'
SERVERS = [
    ("baemax 3.14t, 1 process", [os.path.join(run.FT, "python"), "app_real_baemax.py", str(PORT)]),
    ("FastAPI async, 3 workers", [os.path.join(run.GIL, "uvicorn"), "app_real_fastapi:app", "--workers", "3",
                                  "--port", str(PORT), "--log-level", "error", "--timeout-keep-alive", "120"]),
    ("FastAPI sync def, 3 workers", [os.path.join(run.GIL, "uvicorn"), "app_real_fastapi:app_sync", "--workers", "3",
                                     "--port", str(PORT), "--log-level", "error", "--timeout-keep-alive", "120"]),
]


def cpu_seconds(pid):
    total = 0.0
    queue = [pid]
    while queue:
        current = queue.pop()
        try:
            with open(f"/proc/{current}/stat") as handle:
                parts = handle.read().rsplit(")", 1)[1].split()
            total += (int(parts[11]) + int(parts[12])) / os.sysconf("SC_CLK_TCK")
        except OSError:
            pass
        queue += [int(p) for p in subprocess.run(["pgrep", "-P", str(current)], capture_output=True, text=True).stdout.split()]
    return total


def start(cmd):
    proc = subprocess.Popen(["taskset", "-c", "0,1,2"] + cmd, cwd=run.HERE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    if not run.wait_port(PORT):
        raise SystemExit("server did not start")
    return proc


def stop(proc):
    os.killpg(proc.pid, 15)
    try:
        proc.wait(8)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, 9)
    time.sleep(1.0)


def measure(proc, path, clients, body=None, seconds=5):
    run.load(path, clients, 2, body)  # warm up
    cpu0, t0 = cpu_seconds(proc.pid), time.time()
    result = run.load(path, clients, seconds, body)
    cores = (cpu_seconds(proc.pid) - cpu0) / (time.time() - t0)
    return result, cores


def active():
    print("GET /orders/7?limit=20: validate, wait 5 ms, return 20 rows through a Pydantic model")
    print(f"{'server':30} {'clients':>7} {'rps':>8} {'p50 ms':>8} {'p99 ms':>8} {'cores':>6} {'rss MB':>7}")
    for label, cmd in SERVERS:
        proc = start(cmd)
        try:
            for clients in (100, 500, 2000):
                r, cores = measure(proc, "/orders/7?limit=20", clients)
                bad = int(r.get("errors", 0) + r.get("non2xx", 0))
                print(f"{label:30} {clients:>7} {r['rps']:>8.0f} {r['p50_ms']:>8.1f} {r['p99_ms']:>8.1f} "
                      f"{cores:>6.2f} {run.rss_mb(proc.pid):>7.0f}{'   errors ' + str(bad) if bad else ''}", flush=True)
            r, cores = measure(proc, "/orders", 500, BODY)
            print(f"{label:30} {'POST':>7} {r['rps']:>8.0f} {r['p50_ms']:>8.1f} {r['p99_ms']:>8.1f} "
                  f"{cores:>6.2f} {run.rss_mb(proc.pid):>7.0f}   (500 clients, Pydantic body)", flush=True)
        finally:
            stop(proc)


def idle():
    count = 10000
    print(f"{count} idle keep-alive connections, plus 200 active clients on GET /orders/7?limit=20")
    print(f"{'server':30} {'idle conns':>10} {'rps':>8} {'p50 ms':>8} {'p99 ms':>8} {'rss MB':>7}")
    for label, cmd in SERVERS[:2]:
        proc = start(cmd)
        holder = None
        try:
            r, _ = measure(proc, "/orders/7?limit=20", 200)
            print(f"{label:30} {0:>10} {r['rps']:>8.0f} {r['p50_ms']:>8.1f} {r['p99_ms']:>8.1f} "
                  f"{run.rss_mb(proc.pid):>7.0f}", flush=True)
            holder = subprocess.Popen(["taskset", "-c", run.LOAD_CPUS, sys.executable, "idle_conns.py", str(count),
                                       str(PORT)], cwd=run.HERE, stdout=subprocess.PIPE, text=True)
            line = holder.stdout.readline().strip()
            if not line.startswith("ready"):
                print(f"{label:30} could not open the idle connections: {line!r}")
                continue
            time.sleep(1.0)
            r, _ = measure(proc, "/orders/7?limit=20", 200)
            print(f"{label:30} {count:>10} {r['rps']:>8.0f} {r['p50_ms']:>8.1f} {r['p99_ms']:>8.1f} "
                  f"{run.rss_mb(proc.pid):>7.0f}", flush=True)
        finally:
            if holder is not None:
                holder.kill()
                holder.wait()
            stop(proc)


if __name__ == "__main__":
    {"active": active, "idle": idle}[sys.argv[1] if len(sys.argv) > 1 else "active"]()

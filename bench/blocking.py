"""What do blocked threads cost?  Many clients, every request waits 50 ms.

    python bench/blocking.py

Runs the baemax benchmark app with a large thread limit and reports
throughput, latency, thread count and memory for rising numbers of clients.
"""
import os, re, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run

def threads_of(pid):
    with open(f"/proc/{pid}/status") as f:
        return int(re.search(r"Threads:\s+(\d+)", f.read()).group(1))

def main():
    code = ("import sys; sys.argv=['x']; from app_baemax import app; "
            f"app.run(port={run.PORT}, max_threads=4096, quiet=True)")
    proc = subprocess.Popen(["taskset", "-c", "0,1,2", os.path.join(run.FT, "python"), "-c", code],
                            cwd=run.HERE, start_new_session=True)
    try:
        run.wait_port(run.PORT)
        base = run.rss_mb(proc.pid)
        print(f"idle: {threads_of(proc.pid)} threads, {base:.0f} MB")
        print(f"{'clients':>8} {'ideal rps':>10} {'rps':>8} {'p50 ms':>8} {'p99 ms':>8} {'threads':>8} {'rss MB':>7} {'MB/thread':>10}")
        for clients in (64, 256, 1000, 2000):
            run.load("/sleep", clients, 2)          # let the pool grow
            r = run.load("/sleep", clients, 5)
            n, rss = threads_of(proc.pid), run.rss_mb(proc.pid)
            print(f"{clients:>8} {clients / 0.05:>10.0f} {r['rps']:>8.0f} {r['p50_ms']:>8.1f} {r['p99_ms']:>8.1f} "
                  f"{n:>8} {rss:>7.0f} {(rss - base) / max(1, n - 3):>10.3f}", flush=True)
    finally:
        os.killpg(proc.pid, 15)

if __name__ == "__main__":
    main()

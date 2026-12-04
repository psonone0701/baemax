"""What scaling can this machine give at all? Pure Python loop, sustained, pinned.

Laptop CPUs lower their clock speed when more cores are busy (turbo), so even
perfectly independent threads do not reach Nx. This measures that ceiling.
"""
import os, sys, threading, time

def spin(seconds, out, i):
    end = time.perf_counter() + seconds
    n = 0
    while time.perf_counter() < end:
        t = 0
        for k in range(20_000):
            t += k * k % 7
        n += 1
    out[i] = n

def run(threads, cpus, seconds=4.0):
    os.sched_setaffinity(0, cpus)
    out = [0] * threads
    ts = [threading.Thread(target=spin, args=(seconds, out, i)) for i in range(threads)]
    for t in ts: t.start()
    for t in ts: t.join()
    return sum(out) / seconds

if __name__ == "__main__":
    base = None
    for n, cpus in ((1, {0}), (2, {0, 1}), (3, {0, 1, 2})):
        rate = run(n, cpus)
        base = base or rate
        print(f"{n} thread(s) on {n} core(s): {rate:8.0f} loops/s  -> {rate / base:.2f}x")

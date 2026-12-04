"""Does this machine slow down under sustained load?  (it matters for every benchmark)

    python bench/heat.py [seconds]

Runs the same pure-Python loop on 3 cores and prints the work done in each
5-second window. On a laptop the first windows after a rest are faster (turbo)
and later ones slower (power and heat limits).
"""
import os, sys, threading, time

def spin(stop, counts, i):
    n = 0
    while not stop[0]:
        t = 0
        for k in range(20_000):
            t += k * k % 7
        n += 1
        counts[i] = n

def mhz():
    try:
        vals = [int(open(f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_cur_freq").read()) / 1000 for c in (0, 1, 2)]
        return sum(vals) / len(vals)
    except OSError:
        return 0.0

def temp():
    best = 0.0
    for zone in range(12):
        try:
            best = max(best, int(open(f"/sys/class/thermal/thermal_zone{zone}/temp").read()) / 1000)
        except (OSError, ValueError):
            pass
    return best

if __name__ == "__main__":
    seconds = int(sys.argv[1]) if len(sys.argv) > 1 else 60
    os.sched_setaffinity(0, {0, 1, 2})
    stop = [False]; counts = [0, 0, 0]
    ts = [threading.Thread(target=spin, args=(stop, counts, i)) for i in range(3)]
    print(f"at rest: {mhz():.0f} MHz, {temp():.0f} C")
    for t in ts: t.start()
    last, first = 0, None
    for window in range(seconds // 5):
        time.sleep(5)
        total = sum(counts); rate = (total - last) / 5; last = total
        first = first or rate
        print(f"{(window + 1) * 5:4d} s  {rate:7.0f} loops/s  {100 * rate / first:5.1f}% of the first window   {mhz():5.0f} MHz  {temp():3.0f} C", flush=True)
    stop[0] = True
    for t in ts: t.join()

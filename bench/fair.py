"""A comparison that is fair on a machine that slows down when it gets hot.

    python bench/fair.py            # everything (about 10 minutes)
    python bench/fair.py "API call" # only the tests whose name contains this

A laptop CPU runs fast for some seconds after a rest and slower once it is
warm (see bench/heat.py), so whichever server is measured first looks better
than it is. Here every single measurement is taken the same way:

    start the server, run the load for WARM seconds and throw that away,
    then measure for MEASURE seconds.

and the servers take turns: round 1 measures baemax then FastAPI, round 2
FastAPI then baemax. The table shows both rounds and the clock speed that was
read during each measurement.
"""
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run  # noqa: E402

WARM, MEASURE = 20, 5
PORT = run.PORT
SERVERS = {
    "baemax": {
        "basic": [os.path.join(run.FT, "python"), "app_baemax.py", str(PORT)],
        "real": [os.path.join(run.FT, "python"), "app_real_baemax.py", str(PORT)],
    },
    "fastapi": {
        "basic": [os.path.join(run.GIL, "uvicorn"), "app_fastapi:app", "--workers", "3", "--port", str(PORT),
                  "--log-level", "error"],
        "real": [os.path.join(run.GIL, "uvicorn"), "app_real_fastapi:app", "--workers", "3", "--port", str(PORT),
                 "--log-level", "error"],
    },
}
TESTS = [
    ("JSON", "basic", "/json", 64, None),
    ("URL parameter + query", "basic", "/users/7?q=x", 64, None),
    ("Pydantic body + dependency", "basic", "/items/7?notify=true", 64, '{"name":"pen","price":2.5,"tags":["a","b"]}'),
    ("API call, 5 ms wait, 100 clients", "real", "/orders/7?limit=20", 100, None),
    ("API call, 5 ms wait, 500 clients", "real", "/orders/7?limit=20", 500, None),
]


def mhz():
    try:
        return sum(int(open(f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_cur_freq").read()) for c in (0, 1, 2)) / 3000
    except OSError:
        return 0.0


def measure(server, app, path, clients, body):
    proc = subprocess.Popen(["taskset", "-c", "0,1,2"] + SERVERS[server][app], cwd=run.HERE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        if not run.wait_port(PORT):
            raise SystemExit(f"{server} did not start")
        run.load(path, clients, WARM, body)
        clock = []
        sampler = threading.Timer(MEASURE / 2, lambda: clock.append(mhz()))
        sampler.start()
        result = run.load(path, clients, MEASURE, body)
        sampler.join()
        result["mhz"] = clock[0] if clock else 0.0
        return result
    finally:
        os.killpg(proc.pid, 15)
        try:
            proc.wait(8)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, 9)
        time.sleep(1.0)


if __name__ == "__main__":
    print(f"each number: {WARM} s of load thrown away, then {MEASURE} s measured; servers alternate\n")
    print(f"{'test':34} {'round':>5} {'baemax rps':>11} {'p99 ms':>7} {'MHz':>5}   {'fastapi rps':>11} {'p99 ms':>7} {'MHz':>5}   ratio")
    wanted = sys.argv[1] if len(sys.argv) > 1 else ""
    for name, app, path, clients, body in TESTS:
        if wanted not in name:
            continue
        ratios = []
        for round_number, order in ((1, ("baemax", "fastapi")), (2, ("fastapi", "baemax"))):
            got = {server: measure(server, app, path, clients, body) for server in order}
            b, f = got["baemax"], got["fastapi"]
            ratios.append(b["rps"] / max(1.0, f["rps"]))
            print(f"{name:34} {round_number:>5} {b['rps']:>11.0f} {b['p99_ms']:>7.1f} {b['mhz']:>5.0f}   "
                  f"{f['rps']:>11.0f} {f['p99_ms']:>7.1f} {f['mhz']:>5.0f}   {ratios[-1]:.1f}x", flush=True)
        print(f"{'':34} {'':>5} {'':>11} {'':>7} {'':>5}   {'':>11} {'':>7} {'':>5}   mean {sum(ratios) / len(ratios):.1f}x")

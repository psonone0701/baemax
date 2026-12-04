"""The real server, driven over real sockets."""

import http.client
import json
import socket
import threading
import time

import pytest

from baemax import Baemax, Response, Server, gil_enabled, request


def make_app():
    app = Baemax()

    @app.get("/")
    def index():
        return "hello"

    @app.get("/json")
    def json_view():
        return {"ok": True}

    @app.post("/echo")
    def echo():
        return Response(request.body, mimetype="application/octet-stream")

    @app.post("/len")
    def length():
        return {"len": len(request.body)}

    @app.get("/sleep/<int:ms>")
    def sleep(ms):
        time.sleep(ms / 1000)
        return {"slept": ms, "thread": threading.get_ident()}

    @app.get("/cpu")
    def cpu():
        total = 0
        for i in range(300_000):
            total += i * i % 7
        return {"total": total}

    @app.get("/stream")
    def stream():
        def parts():
            for n in range(5):
                yield f"part{n};"
        return Response(parts(), mimetype="text/plain")

    @app.get("/big")
    def big():
        return b"x" * 3_000_000

    @app.get("/boom")
    def boom():
        raise RuntimeError("boom")

    @app.get("/empty")
    def empty():
        return "", 204

    return app


@pytest.fixture
def server():
    srv = Server(make_app(), "127.0.0.1", 0, quiet=True, max_body_size=5_000_000,
                 keepalive_timeout=30, graceful_timeout=3)
    srv.start()
    yield srv
    srv.stop()


def connect(server):
    return http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)


def raw(server, payload: bytes, wait=0.3, read_until_close=False) -> bytes:
    """Send raw bytes and return whatever comes back."""
    sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    sock.sendall(payload)
    sock.settimeout(wait if not read_until_close else 5)
    data = b""
    try:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    except (socket.timeout, TimeoutError):
        pass
    sock.close()
    return data


def test_basic_get_and_keepalive(server):
    conn = connect(server)
    for _ in range(3):  # three requests on one connection
        conn.request("GET", "/")
        resp = conn.getresponse()
        assert resp.status == 200 and resp.read() == b"hello"
        assert resp.getheader("Content-Type") == "text/html; charset=utf-8"
        assert resp.getheader("Date")
    conn.request("GET", "/json")
    resp = conn.getresponse()
    assert json.loads(resp.read()) == {"ok": True}
    conn.close()


def test_post_bodies(server):
    conn = connect(server)
    conn.request("POST", "/echo", body=b"abc" * 10)
    assert conn.getresponse().read() == b"abc" * 10
    big = bytes(range(256)) * 8000  # 2 MB, arrives in many pieces
    conn.request("POST", "/echo", body=big)
    assert conn.getresponse().read() == big
    conn.close()


def test_chunked_request_body(server):
    conn = connect(server)
    conn.putrequest("POST", "/echo")
    conn.putheader("Transfer-Encoding", "chunked")
    conn.endheaders()
    for piece in (b"hello ", b"chunked ", b"world"):
        conn.send(b"%x\r\n%b\r\n" % (len(piece), piece))
        time.sleep(0.02)
    conn.send(b"0\r\n\r\n")
    assert conn.getresponse().read() == b"hello chunked world"
    conn.request("GET", "/")  # the connection is still usable
    assert conn.getresponse().read() == b"hello"
    conn.close()


def test_expect_100_continue(server):
    sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    sock.sendall(b"POST /len HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\nExpect: 100-continue\r\n\r\n")
    assert sock.recv(1024).startswith(b"HTTP/1.1 100 Continue")
    sock.sendall(b"12345")
    assert b'{"len":5}' in sock.recv(4096)
    sock.close()


def test_request_split_into_tiny_pieces(server):
    sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    message = b"POST /len HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\nabcd"
    for i in range(len(message)):
        sock.sendall(message[i:i + 1])
        time.sleep(0.002)
    assert b'{"len":4}' in sock.recv(4096)
    sock.close()


def test_pipelined_requests(server):
    data = raw(server, b"GET / HTTP/1.1\r\nHost: x\r\n\r\nGET /json HTTP/1.1\r\nHost: x\r\n\r\n"
                       b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n", read_until_close=True)
    assert data.count(b"HTTP/1.1 200 OK") == 3
    assert data.index(b"hello") < data.index(b'{"ok":true}') < data.rindex(b"hello")
    assert b"Connection: close" in data


def test_head_and_204(server):
    conn = connect(server)
    conn.request("HEAD", "/")
    resp = conn.getresponse()
    assert resp.status == 200 and resp.getheader("Content-Length") == "5" and resp.read() == b""
    conn.request("GET", "/empty")
    resp = conn.getresponse()
    assert resp.status == 204 and resp.read() == b"" and resp.getheader("Content-Length") is None
    conn.request("GET", "/")
    assert conn.getresponse().read() == b"hello"
    conn.close()


def test_streaming_response_is_chunked(server):
    data = raw(server, b"GET /stream HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n", read_until_close=True)
    assert b"Transfer-Encoding: chunked" in data
    assert data.endswith(b"0\r\n\r\n")
    conn = connect(server)
    conn.request("GET", "/stream")
    assert conn.getresponse().read() == b"part0;part1;part2;part3;part4;"
    conn.close()


def test_http10(server):
    data = raw(server, b"GET /stream HTTP/1.0\r\n\r\n", read_until_close=True)
    assert b"Transfer-Encoding" not in data and data.endswith(b"part4;")
    data = raw(server, b"GET / HTTP/1.0\r\nConnection: keep-alive\r\n\r\n")
    assert b"Connection: keep-alive" in data and data.endswith(b"hello")


def test_large_response(server):
    conn = connect(server)
    conn.request("GET", "/big")
    body = conn.getresponse().read()
    assert len(body) == 3_000_000 and body == b"x" * 3_000_000
    conn.close()


@pytest.mark.parametrize("payload, status", [
    (b"GARBAGE\r\n\r\n", b"400"),
    (b"GET / HTTP/1.1\r\n\r\n", b"400"),                                   # no Host
    (b"GET / HTTP/2.0\r\nHost: x\r\n\r\n", b"505"),
    (b"GET / HTTP/1.1\r\nHost: x\r\nBad Header: 1\r\n\r\n", b"400"),       # space in name
    (b"GET / HTTP/1.1\r\nHost: x\r\nX: a\r\n folded\r\n\r\n", b"400"),     # folded header
    (b"GET / HTTP/1.1\r\nHost: x\r\nX: a\nY: b\r\n\r\n", b"400"),          # bare LF
    (b"POST /len HTTP/1.1\r\nHost: x\r\nContent-Length: 3\r\nContent-Length: 4\r\n\r\nabcd", b"400"),
    (b"POST /len HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n", b"400"),
    (b"POST /len HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n", b"400"),
    (b"POST /len HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\nZZ\r\nab\r\n0\r\n\r\n", b"400"),
    (b"POST /len HTTP/1.1\r\nHost: x\r\nContent-Length: 999999999\r\n\r\n", b"413"),
    (b"GET /" + b"a" * 40000 + b" HTTP/1.1\r\nHost: x\r\n\r\n", b"431"),
])
def test_malformed_requests_are_rejected(server, payload, status):
    data = raw(server, payload, read_until_close=True)
    assert data.startswith(b"HTTP/1.1 " + status), data[:80]
    assert b"Connection: close" in data


def test_error_in_handler_keeps_server_alive(server, capfd):
    conn = connect(server)
    conn.request("GET", "/boom")
    resp = conn.getresponse()
    assert resp.status == 500
    resp.read()
    conn.request("GET", "/")
    assert conn.getresponse().read() == b"hello"
    conn.close()
    assert "boom" in capfd.readouterr().err


def test_many_concurrent_clients(server):
    errors = []

    def client(n):
        try:
            conn = connect(server)
            for i in range(50):
                body = f"{n}-{i}".encode()
                conn.request("POST", "/echo", body=body)
                assert conn.getresponse().read() == body
            conn.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=client, args=(n,)) for n in range(32)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors[:3]


def fetch_all(server, path, count):
    results = [None] * count

    def one(i):
        conn = connect(server)
        conn.request("GET", path)
        results[i] = json.loads(conn.getresponse().read())
        conn.close()

    threads = [threading.Thread(target=one, args=(i,)) for i in range(count)]
    started = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results, time.perf_counter() - started


def test_blocking_handlers_run_concurrently_and_pool_grows():
    srv = Server(make_app(), "127.0.0.1", 0, quiet=True, min_threads=2, max_threads=64)
    srv.start()
    try:
        assert srv.thread_count == 2
        # 40 requests that each sleep 300 ms. Two threads alone would need 6 s.
        results, elapsed = fetch_all(srv, "/sleep/300", 40)
        assert all(r["slept"] == 300 for r in results)
        assert elapsed < 3.0, f"took {elapsed:.2f}s: the pool did not grow"
        assert srv.thread_count > 2
        assert len({r["thread"] for r in results}) > 2
    finally:
        srv.stop()


def test_fixed_pool_does_not_grow():
    srv = Server(make_app(), "127.0.0.1", 0, quiet=True, threads=2)
    srv.start()
    try:
        results, elapsed = fetch_all(srv, "/sleep/200", 6)
        assert srv.thread_count == 2
        assert elapsed >= 0.55  # 6 requests, 2 at a time, 200 ms each
    finally:
        srv.stop()


@pytest.mark.skipif(gil_enabled(), reason="needs a free-threaded Python (no GIL)")
def test_cpu_work_runs_in_parallel_without_the_gil():
    srv = Server(make_app(), "127.0.0.1", 0, quiet=True, threads=4)
    srv.start()
    try:
        fetch_all(srv, "/cpu", 4)  # warm up
        _, one = fetch_all(srv, "/cpu", 1)
        _, four = fetch_all(srv, "/cpu", 4)
        # With a GIL four requests take about 4x one request. Without it they overlap.
        assert four < one * 2.5, f"1 request {one:.3f}s, 4 requests {four:.3f}s: not parallel"
    finally:
        srv.stop()


def test_idle_connections_are_closed():
    srv = Server(make_app(), "127.0.0.1", 0, quiet=True, threads=2, keepalive_timeout=0.5)
    srv.start()
    try:
        sock = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
        sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        assert b"hello" in sock.recv(4096)
        sock.settimeout(4)
        assert sock.recv(4096) == b""  # the server closed the idle connection
        sock.close()
    finally:
        srv.stop()


def test_slow_client_does_not_block_a_worker():
    srv = Server(make_app(), "127.0.0.1", 0, quiet=True, threads=1)
    srv.start()
    try:
        stalled = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
        stalled.sendall(b"POST /len HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\npartial")
        time.sleep(0.1)
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3)
        conn.request("GET", "/")  # the only worker must still be free
        assert conn.getresponse().read() == b"hello"
        conn.close()
        stalled.close()
    finally:
        srv.stop()


def test_graceful_stop_finishes_running_requests_and_runs_shutdown():
    app = make_app()
    events = []
    app.on_startup(lambda: events.append("up"))
    app.on_shutdown(lambda: events.append("down"))
    srv = Server(app, "127.0.0.1", 0, quiet=True, threads=2, graceful_timeout=5)
    srv.start()
    assert events == ["up"]
    result = {}

    def slow():
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
        conn.request("GET", "/sleep/400")
        result["body"] = json.loads(conn.getresponse().read())

    t = threading.Thread(target=slow)
    t.start()
    time.sleep(0.15)
    srv.stop()
    t.join(5)
    assert result["body"]["slept"] == 400
    assert events == ["up", "down"]
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", srv.port), timeout=0.5)


def test_sigterm_is_noticed_even_when_another_thread_receives_it(tmp_path):
    """The kernel may deliver a signal to any thread. The server must still stop."""
    import subprocess
    import sys
    import textwrap
    import urllib.request

    script = tmp_path / "app_signal.py"
    script.write_text(textwrap.dedent("""
        import signal, sys, threading
        from baemax import Baemax

        app = Baemax()

        @app.get("/")
        def index():
            return "up"

        # A background thread of the application, started from the main
        # thread, so it can receive signals like any ordinary thread.
        go = threading.Event()

        def background():
            go.wait()
            signal.pthread_kill(threading.get_ident(), signal.SIGTERM)   # SIGTERM lands on THIS thread

        threading.Thread(target=background, daemon=True).start()

        @app.get("/signal-other-thread")
        def hit():
            go.set()
            return "sent"

        app.run(port=int(sys.argv[1]), threads=4, quiet=True)
    """))
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    proc = subprocess.Popen([sys.executable, str(script), str(port)])
    try:
        for _ in range(100):
            try:
                assert urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1).read() == b"up"
                break
            except OSError:
                time.sleep(0.05)
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/signal-other-thread", timeout=2).read() == b"sent"
        assert proc.wait(5) == 0   # stopped cleanly, and soon
    finally:
        if proc.poll() is None:
            proc.kill()

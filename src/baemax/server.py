"""The baemax HTTP/1.1 server.

How it works
------------
All worker threads wait on ONE epoll set. Every connection is registered with
EPOLLONESHOT, so the kernel gives a readable connection to exactly one waiting
thread, and no other thread sees it again until that thread re-arms it. There
is no accept thread, no hand-off queue and no lock on the request path: the
kernel is the queue.

A worker that receives a connection reads what has arrived without blocking.
If the request is not complete yet, it stores the partial data on the
connection and goes back to waiting, so a slow client never holds a thread.
Once a request is complete the worker runs the handler (which may block) and
writes the response.

Thread count
------------
With ``threads=None`` the pool is adaptive. It starts with one thread per CPU.
A supervisor thread sleeps on the epoll set itself, which is readable exactly
while an event is ready that no worker has taken. When that lasts for a
millisecond and the workers are *blocked* (sleeping in a database call, a
lock, ``time.sleep``...), the pool grows, up to ``max_threads``. Growth is sized from the CPU the current threads
use and stops near 90% of the cores; while the process uses all of its cores,
threads are retired again, because more runnable threads than cores only queue
for the CPU. Workers that are busy computing do not trigger growth, since
more threads than cores would not make CPU-bound work faster. Idle surplus
threads exit after a few seconds.

Only Linux is supported by this server (it needs epoll). On other systems run
the app under any WSGI server: a Baemax app is also a WSGI callable.
"""

import _thread
import gc
import os
import select
import signal
import socket
import sys
import threading
import time
import traceback
from time import monotonic, time as wall_time

from ._ft import FREE_THREADED_BUILD, gil_enabled, own_float, own_int, shared
from .http import http_date, phrase
from ._request import Request

_RawSocket = socket.SocketType
_set_thread_name = getattr(_thread, "set_name", None)
_HEXDIGITS = b"0123456789abcdefABCDEF"


class _Conn:
    """One client connection. Only the thread that holds its event touches it."""

    __slots__ = ("sock", "fd", "addr", "buf", "state", "req", "need", "have", "parts",
                 "cbuf", "trailers", "last", "began", "active")

    def __init__(self, sock, fd, addr, now):
        self.sock = sock
        self.fd = fd
        self.addr = addr
        self.buf = b""        # unparsed bytes of the next request head
        self.state = 0        # 0 reading head, 1 reading sized body, 2 reading chunked body
        self.req = None       # parsed head while the body is still arriving
        self.need = 0
        self.have = 0
        self.parts = None
        self.cbuf = None
        self.trailers = False
        self.last = now       # last time bytes arrived
        self.began = now      # when the current request started arriving
        self.active = False   # True while a worker is handling it


class _Worker:
    """Everything one worker thread needs, owned by that thread.

    Numbers are copied (``own_int``) and bound methods are created here so the
    request path never loads an object that other threads are loading too.
    """

    def __init__(self, server, wid):
        ep = server._ep
        self.wid = wid
        self.poll = ep.poll
        self.modify = ep.modify
        self.register = ep.register
        self.accept = server._lsock._accept
        self.conns = server._conns
        self.lfd = own_int(server._lfd)
        self.wfd = own_int(server._wake)
        self.family = own_int(server._family)
        self.flags = own_int(select.EPOLLIN | select.EPOLLONESHOT)
        self.max_header = own_int(server.max_header_size)
        self.max_body = own_int(server.max_body_size)
        self.write_timeout = own_float(server.write_timeout)
        self.idle_poll = None if server._idle_exit is None else own_float(server._idle_exit)
        self.access_log = bool(server.access_log)
        self.status_lines = {}
        self.date_ts = 0
        self.date = ""
        self.busy = False
        self.stopping = False
        self.retire = False  # set by the supervisor to shrink the pool
        self.native_id = threading.get_native_id()
        self.dispatch = server.app._get_dispatcher().handle


def parse_head(head: bytes):
    """Parse a request head (everything before the blank line).

    Returns ``(method, target, version, headers)`` with header names
    lowercased, or an int HTTP status when the head must be rejected.
    """
    text = head.decode("latin-1")
    lines = text.split("\r\n")
    count = len(lines) - 1
    # Bare CR or LF, or a NUL byte, anywhere in the head is rejected: they are
    # the raw material of request-smuggling attacks.
    if text.count("\n") != count or text.count("\r") != count or "\x00" in text:
        return 400
    first = lines[0].split(" ")
    if len(first) != 3:
        return 400
    method, target, version = first
    if version != "HTTP/1.1" and version != "HTTP/1.0":
        return 505 if version[:5] == "HTTP/" else 400
    if not method or not target:
        return 400
    if target[0] != "/" and target != "*" and target[:7] != "http://" and target[:8] != "https://":
        return 400
    headers = {}
    for index in range(1, count + 1):
        line = lines[index]
        colon = line.find(":")
        if colon <= 0:
            return 400
        name = line[:colon]
        if " " in name or "\t" in name:  # also rejects folded header lines
            return 400
        name = name.lower()
        value = line[colon + 1:].strip(" \t")
        if name in headers:
            if name == "content-length":
                if headers[name] != value:
                    return 400
            elif name == "host" or name == "transfer-encoding":
                return 400
            elif name == "cookie":
                headers[name] = headers[name] + "; " + value
            else:
                headers[name] = headers[name] + ", " + value
        else:
            headers[name] = value
    return method, target, version, headers


def _dechunk(conn, max_body):
    """Decode what has arrived of a chunked body.

    Returns 0 when more data is needed, 1 when the body is complete, or an
    HTTP status to reject the request with.
    """
    buf = conn.cbuf
    pos = 0
    result = 0
    while True:
        line_end = buf.find(b"\r\n", pos)
        if line_end < 0:
            if len(buf) - pos > 4096:
                result = 400
            break
        if conn.trailers:
            if line_end == pos:  # blank line: end of the body
                pos = line_end + 2
                result = 1
                break
            pos = line_end + 2
            continue
        size_text = bytes(buf[pos:line_end]).partition(b";")[0].strip()
        if not size_text or len(size_text) > 16 or size_text.strip(_HEXDIGITS):
            result = 400
            break
        size = int(size_text, 16)
        if size == 0:
            conn.trailers = True
            pos = line_end + 2
            continue
        if conn.have + size > max_body:
            result = 413
            break
        data_end = line_end + 2 + size
        if len(buf) < data_end + 2:
            break
        if buf[data_end:data_end + 2] != b"\r\n":
            result = 400
            break
        conn.parts.append(bytes(buf[line_end + 2:data_end]))
        conn.have += size
        pos = data_end + 2
    if pos:
        del buf[:pos]
    return result


def _send(sock, data, timeout) -> bool:
    """Send all of ``data`` on a non-blocking socket. False when the client is gone."""
    try:
        sent = sock.send(data)
    except BlockingIOError:
        sent = 0
    except OSError:
        return False
    if sent == len(data):
        return True
    return _send_rest(sock, memoryview(data)[sent:], timeout)


def _send_two(sock, head, body, timeout) -> bool:
    """Send head and a large body without first copying them into one buffer."""
    try:
        sent = sock.sendmsg((head, body))
    except BlockingIOError:
        sent = 0
    except OSError:
        return False
    if sent == len(head) + len(body):
        return True
    if sent < len(head):
        return _send_rest(sock, memoryview(head)[sent:], timeout) and _send_rest(sock, memoryview(body), timeout)
    return _send_rest(sock, memoryview(body)[sent - len(head):], timeout)


def _send_rest(sock, view, timeout) -> bool:
    # The socket buffer is full (slow client or a large body): wait for it.
    try:
        sock.settimeout(timeout)
        sock.sendall(view)
        return True
    except OSError:
        return False
    finally:
        try:
            sock.settimeout(0.0)
        except OSError:
            pass


def _close(w, conn):
    conns = w.conns
    fd = conn.fd
    if fd < len(conns) and conns[fd] is conn:
        conns[fd] = None
    try:
        conn.sock.close()
    except OSError:
        pass


def _rearm(w, conn):
    """Give the connection back to epoll. The caller must not touch it afterwards."""
    conn.active = False
    try:
        w.modify(conn.fd, w.flags)
    except (OSError, ValueError):
        _close(w, conn)


def _reject(w, conn, status):
    """Answer a request that cannot be parsed, then close the connection."""
    text = f"{status} {phrase(status)}"
    body = (text + "\n").encode("latin-1")
    head = (f"HTTP/1.1 {text}\r\nContent-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode("latin-1")
    sock = conn.sock
    if _send(sock, head + body, 1.0):
        try:
            sock.shutdown(socket.SHUT_WR)
            for _ in range(16):  # drain what the client already sent so it can read our answer
                if not sock.recv(65536):
                    break
        except OSError:
            pass
    _close(w, conn)


def _serve(w, conn):
    """Called when a connection is readable: read, and run every complete request."""
    try:
        data = conn.sock.recv(65536)
    except BlockingIOError:
        _rearm(w, conn)
        return
    except OSError:
        _close(w, conn)
        return
    if not data:  # the client closed, or the idle reaper shut the socket down
        _close(w, conn)
        return
    conn.last = monotonic()
    while True:
        state = conn.state
        if state == 0:
            buf = conn.buf
            if buf:
                buf += data
            else:
                buf = data
                conn.began = conn.last
            if buf[0] == 13 or buf[0] == 10:  # stray blank lines before a request
                buf = buf.lstrip(b"\r\n")
                if not buf:
                    conn.buf = b""
                    _rearm(w, conn)
                    return
            end = buf.find(b"\r\n\r\n")
            if end < 0:
                if len(buf) > w.max_header:
                    _reject(w, conn, 431)
                    return
                conn.buf = buf
                _rearm(w, conn)
                return
            if end > w.max_header:
                _reject(w, conn, 431)
                return
            parsed = parse_head(buf[:end])
            if type(parsed) is int:
                _reject(w, conn, parsed)
                return
            method, target, version, headers = parsed
            if version == "HTTP/1.1" and "host" not in headers:
                _reject(w, conn, 400)
                return
            start = end + 4
            encoding = headers.get("transfer-encoding")
            length = headers.get("content-length")
            if encoding is None:
                if length is None:
                    body = b""
                    rest = buf[start:] if len(buf) > start else b""
                else:
                    if len(length) > 18 or not (length.isascii() and length.isdigit()):
                        _reject(w, conn, 400)
                        return
                    need = int(length)
                    if need > w.max_body:
                        _reject(w, conn, 413)
                        return
                    have = len(buf) - start
                    if have >= need:
                        body = buf[start:start + need]
                        rest = buf[start + need:]
                    else:
                        conn.state = 1
                        conn.req = parsed
                        conn.need = need
                        conn.have = have
                        conn.parts = [buf[start:]] if have else []
                        conn.buf = b""
                        if headers.get("expect", "").lower() == "100-continue":
                            _send(conn.sock, b"HTTP/1.1 100 Continue\r\n\r\n", w.write_timeout)
                        _rearm(w, conn)
                        return
            else:
                # A request with both Transfer-Encoding and Content-Length is
                # ambiguous (request smuggling), so it is refused outright.
                if length is not None or encoding.lower() != "chunked":
                    _reject(w, conn, 400)
                    return
                conn.state = 2
                conn.req = parsed
                conn.cbuf = bytearray(buf[start:])
                conn.parts = []
                conn.have = 0
                conn.trailers = False
                conn.buf = b""
                if headers.get("expect", "").lower() == "100-continue":
                    _send(conn.sock, b"HTTP/1.1 100 Continue\r\n\r\n", w.write_timeout)
                data = b""
                continue
        elif state == 1:
            conn.parts.append(data)
            conn.have += len(data)
            need = conn.need
            if conn.have < need:
                _rearm(w, conn)
                return
            blob = b"".join(conn.parts)
            body = blob[:need]
            rest = blob[need:]
            method, target, version, headers = conn.req
            conn.state = 0
            conn.req = conn.parts = None
        else:
            if data:
                conn.cbuf += data
            outcome = _dechunk(conn, w.max_body)
            if outcome == 0:
                _rearm(w, conn)
                return
            if outcome != 1:
                _reject(w, conn, outcome)
                return
            body = b"".join(conn.parts)
            rest = bytes(conn.cbuf)
            method, target, version, headers = conn.req
            conn.state = 0
            conn.req = conn.parts = conn.cbuf = None
        conn.buf = b""
        if not _handle(w, conn, method, target, version, headers, body):
            _close(w, conn)
            return
        if not rest:
            _rearm(w, conn)
            return
        data = rest  # the client pipelined another request


def _handle(w, conn, method, target, version, headers, body) -> bool:
    """Run the app for one request and write the response. Returns keep-alive."""
    started = monotonic() if w.access_log else 0.0
    req = Request(method, target, headers, body, conn.addr)
    resp = w.dispatch(req)

    connection = headers.get("connection")
    if version == "HTTP/1.1":
        http11 = True
        keep = connection is None or "close" not in connection.lower()
    else:
        http11 = False
        keep = connection is not None and "keep-alive" in connection.lower()
    if w.stopping:
        keep = False

    status = resp.status
    line = w.status_lines.get(status)
    if line is None:
        code = int(status)
        if not 100 <= code <= 999:
            code = 500
        line = w.status_lines[status] = "HTTP/1.1 %d %s\r\n" % (code, phrase(code))
    now = int(wall_time())
    if now != w.date_ts:
        w.date_ts = now
        w.date = http_date(now)

    stream = resp.stream
    explicit_length = None
    items = resp._headers
    if items is None:
        content_type = resp._ct
        extra = "" if content_type is None else f"Content-Type: {content_type}\r\n"
    else:
        extra = ""
        for name, value in items._items:
            if len(name) == 14 and name.lower() == "content-length":
                explicit_length = value
            else:
                extra += f"{name}: {value}\r\n"
    if stream is not None and explicit_length is None and not http11:
        keep = False  # HTTP/1.0 has no chunking: the body ends when we close
    if not keep:
        extra += "Connection: close\r\n"
    elif not http11:
        extra += "Connection: keep-alive\r\n"

    sock = conn.sock
    try:
        if stream is None:
            payload = resp.body
            if status == 204 or status == 304 or status < 200:
                head = f"{line}Date: {w.date}\r\n{extra}\r\n".encode("latin-1")
                payload = b""
            else:
                head = f"{line}Content-Length: {len(payload)}\r\nDate: {w.date}\r\n{extra}\r\n".encode("latin-1")
                if method == "HEAD":
                    payload = b""
            if len(payload) < 65536:
                ok = _send(sock, head + payload if payload else head, w.write_timeout)
            else:
                ok = _send_two(sock, head, payload, w.write_timeout)
            size = len(payload)
        else:
            ok, size = _send_stream(w, sock, line, extra, stream, explicit_length, http11, method == "HEAD")
    except UnicodeEncodeError:
        sys.stderr.write(f"baemax: a response header for {method} {target} is not latin-1 text\n")
        ok = False
        size = 0
    if w.access_log:
        sys.stderr.write('%s "%s %s" %d %d %.1fms\n' % (
            req.remote_addr, method, target, status, size, (monotonic() - started) * 1000.0))
    return ok and keep


def _send_stream(w, sock, line, extra, stream, explicit_length, http11, head_only):
    """Send an iterable body piece by piece. Returns (ok, bytes sent)."""
    chunked = explicit_length is None and http11
    if chunked:
        framing = "Transfer-Encoding: chunked\r\n"
    elif explicit_length is not None:
        framing = f"Content-Length: {explicit_length}\r\n"
    else:
        framing = ""
    timeout = w.write_timeout
    sent = 0
    ok = _send(sock, f"{line}{framing}Date: {w.date}\r\n{extra}\r\n".encode("latin-1"), timeout)
    try:
        if ok and not head_only:
            for chunk in stream:
                if type(chunk) is str:
                    chunk = chunk.encode("utf-8")
                if not chunk:
                    continue
                sent += len(chunk)
                if chunked:
                    chunk = b"%x\r\n%b\r\n" % (len(chunk), chunk)
                if not _send(sock, chunk, timeout):
                    ok = False
                    break
            if ok and chunked:
                ok = _send(sock, b"0\r\n\r\n", timeout)
    except Exception:
        # The status line is already out, so the only honest signal left is
        # to cut the connection: the client sees an incomplete body.
        traceback.print_exc()
        ok = False
    finally:
        closer = getattr(stream, "close", None)
        if closer is not None:
            try:
                closer()
            except Exception:
                traceback.print_exc()
    return ok, sent


def _block_stop_signals():
    """Called at the start of every server thread: leave SIGTERM and SIGINT to the main thread.

    A signal sent to the process goes to some thread that has not blocked it.
    Blocking it here means it reaches the main thread, which is the one that
    runs Python's signal handlers, so a stop request is acted on at once.
    """
    try:
        signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGTERM, signal.SIGINT))
    except (AttributeError, ValueError, OSError):
        pass


def _thread_blocked(native_id) -> bool:
    """True when the thread is sleeping (blocked), False when it is running or runnable."""
    try:
        with open(f"/proc/self/task/{native_id}/stat", "rb") as handle:
            data = handle.read()
    except OSError:
        return False
    state = data[data.rfind(b")") + 2:][:1]
    return state != b"R" and state != b""


class Server:
    """Threaded HTTP/1.1 server for a Baemax app.

    ``threads``            fixed number of worker threads. Leave it None for
                           the adaptive pool described in the module docstring.
    ``min_threads``        adaptive pool: threads kept alive (default: CPU count).
    ``max_threads``        adaptive pool: upper limit (default 256). This is the number of
                           requests that can be inside a handler at once. On a
                           free-threaded build a thread costs about 0.45 MB of memory
                           while it exists (measured on CPython 3.14t).
    ``keepalive_timeout``  seconds an idle keep-alive connection is kept open.
    ``read_timeout``       seconds a request may stall while arriving.
    ``write_timeout``      seconds a blocked write to a slow client may take.
    ``max_header_size``    largest accepted request head, in bytes.
    ``max_body_size``      largest accepted request body (default: the app's).
    ``access_log``         write one line per request to stderr.
    ``reuse_port``         set SO_REUSEPORT so several processes can share the port.
    ``gc_freeze``          call gc.freeze() after startup (default True).
    ``cpu_target``         adaptive pool: the share of the cores the pool may fill before
                           it stops adding threads (default 0.9). A little above it,
                           threads are retired. Higher gives a few percent more peak
                           throughput and much worse worst-case latency under overload.
    """

    def __init__(self, app, host="127.0.0.1", port=8000, *, threads=None, min_threads=None,
                 max_threads=None, backlog=1024, keepalive_timeout=30.0, read_timeout=30.0,
                 write_timeout=30.0, max_header_size=32 * 1024, max_body_size=None,
                 access_log=False, reuse_port=False, quiet=False, graceful_timeout=10.0,
                 gc_freeze=True, cpu_target=0.9):
        if not hasattr(select, "epoll"):
            raise RuntimeError(
                "The baemax server needs Linux (epoll). On this system, run the app under a "
                "WSGI server instead: a Baemax app is a WSGI callable."
            )
        self.app = app
        self.host = host
        self.port = port
        cpus = os.process_cpu_count() or 1
        if threads is not None:
            self._adaptive = False
            self.min_threads = self.max_threads = max(1, int(threads))
        else:
            self._adaptive = True
            self.min_threads = max(1, int(min_threads or cpus))
            self.max_threads = max(self.min_threads, int(max_threads or 256))
        self._idle_exit = 5.0 if self._adaptive and self.max_threads > self.min_threads else None
        self.backlog = backlog
        self.keepalive_timeout = keepalive_timeout
        self.read_timeout = read_timeout
        self.write_timeout = write_timeout
        self.max_header_size = max_header_size
        self.max_body_size = app.max_body_size if max_body_size is None else max_body_size
        self.access_log = access_log
        self.reuse_port = reuse_port
        self.quiet = quiet
        self.graceful_timeout = graceful_timeout
        self.gc_freeze = gc_freeze
        if not 0.5 <= cpu_target <= 1.0:
            raise ValueError("cpu_target must be between 0.5 and 1.0")
        self.cpu_target = cpu_target
        self._lock = threading.Lock()
        self._workers = {}
        self._handles = {}
        self._next_id = 0
        self._thread_count = 0
        self._cpus = cpus
        self._cpu_mark = (0.0, 0.0)  # (wall clock, process CPU seconds) of the last sample
        self._hot = 0                # CPU samples in a row at saturation
        self._running = False
        self._stop_evt = threading.Event()
        self._supervisor = None
        self._lsock = None
        self._ep = None
        self._wake = -1

    # -- lifecycle ------------------------------------------------------------

    @property
    def thread_count(self) -> int:
        """Worker threads alive right now."""
        return self._thread_count

    def start(self):
        """Bind, run the app's startup hooks and start the worker threads."""
        if self._running:
            return
        self._raise_fd_limit()
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        lsock = socket.socket(family, socket.SOCK_STREAM)
        try:
            lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if self.reuse_port:
                lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            lsock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # inherited by accepted sockets
            lsock.bind((self.host, self.port))
            lsock.listen(self.backlog)
            lsock.setblocking(False)
        except BaseException:
            lsock.close()
            raise
        self.port = lsock.getsockname()[1]
        self._lsock = lsock
        self._family = int(family)
        self._lfd = lsock.fileno()
        self._ep = select.epoll()
        self._wake = os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC)
        self._conns = shared([None] * 4096)
        self._ep.register(self._lfd, select.EPOLLIN | select.EPOLLONESHOT)
        self._ep.register(self._wake, select.EPOLLIN)
        self._stop_evt.clear()
        self._running = True
        try:
            self.app.startup()
        except BaseException:
            self._running = False
            self._release()
            raise
        self.app.prepare()
        if self.gc_freeze:
            # Everything imported and built so far lives for the whole run.
            # Freezing it keeps the collector from re-scanning it on every
            # pass, which matters because a pass pauses all threads.
            gc.collect()
            gc.freeze()
        self._spawn(self.min_threads)
        self._supervisor = threading.Thread(target=self._supervise, name="baemax-supervisor", daemon=True)
        self._supervisor.start()

    def serve_forever(self):
        """Start the server and block until Ctrl-C, SIGTERM or stop()."""
        self.start()
        if not self.quiet:
            self._banner()
        previous = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                current = signal.getsignal(signum)
                if signum == signal.SIGINT and current is signal.SIG_IGN:
                    continue  # started in the background with Ctrl-C ignored: keep it that way
                previous[signum] = signal.signal(signum, lambda *_: self._stop_evt.set())
        try:
            # Short waits, not one long one. The kernel may hand a signal to
            # any thread; Python runs the handler in the main thread, but only
            # once the main thread is awake. With a long wait a SIGTERM that
            # landed on another thread would go unnoticed (seen in testing).
            while not self._stop_evt.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            # Handlers go back first, so a second Ctrl-C interrupts a slow shutdown.
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            if not self.quiet:
                sys.stderr.write("baemax: shutting down (waiting for running requests)\n")
            self.stop()

    def stop(self):
        """Stop accepting, let running requests finish, then shut the app down."""
        with self._lock:
            if not self._running:
                return
            self._running = False
            workers = list(self._workers.values())
            handles = list(self._handles.values())
        self._stop_evt.set()
        for worker in workers:
            worker.stopping = True
        try:
            self._ep.unregister(self._lfd)
        except (OSError, ValueError):
            pass
        os.eventfd_write(self._wake, 1)  # stays readable: wakes every waiting worker
        deadline = monotonic() + self.graceful_timeout
        for handle in handles:
            try:
                handle.join(max(0.0, deadline - monotonic()))
            except RuntimeError:
                pass
        if self._supervisor is not None and self._supervisor is not threading.current_thread():
            self._supervisor.join(1.0)
        for conn in list(self._conns):
            if conn is not None:
                try:
                    conn.sock.close()
                except OSError:
                    pass
        self._release()
        self.app.shutdown()

    def _release(self):
        for closer in (self._lsock.close, self._ep.close):
            try:
                closer()
            except OSError:
                pass
        if self._wake >= 0:
            try:
                os.close(self._wake)
            except OSError:
                pass
            self._wake = -1

    @staticmethod
    def _raise_fd_limit():
        # Each connection is a file descriptor; the usual soft limit of 1024 is small.
        try:
            import resource

            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            wanted = 65536 if hard == resource.RLIM_INFINITY else min(hard, 65536)
            if soft < wanted:
                resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        except (ImportError, ValueError, OSError):
            pass

    def _banner(self):
        host = f"[{self.host}]" if ":" in self.host else self.host
        version = sys.version.split()[0]
        if not gil_enabled():
            mode = "free-threaded, GIL off: threads run in parallel"
        elif FREE_THREADED_BUILD:
            mode = "free-threaded build, but the GIL is ON"
        else:
            mode = "GIL build"
        pool = (f"{self.min_threads} to {self.max_threads} threads (adaptive)" if self._adaptive
                else f"{self.min_threads} threads")
        out = [f"baemax serving on http://{host}:{self.port}", f"  Python {version} ({mode})", f"  {pool}"]
        if gil_enabled():
            if FREE_THREADED_BUILD:
                out.append("  warning: something re-enabled the GIL (usually a C extension that is not "
                           "free-threading ready). Run with PYTHON_GIL=0 to force it off.")
            else:
                out.append("  warning: this Python has a GIL, so only one thread runs Python code at a "
                           "time. Use a free-threaded build (python3.14t) to use every core.")
        sys.stderr.write("\n".join(out) + "\n")

    # -- workers --------------------------------------------------------------

    def _spawn(self, count) -> int:
        """Start up to ``count`` more worker threads. Returns how many were started."""
        with self._lock:
            if not self._running:
                return 0
            count = min(count, self.max_threads - self._thread_count)
            if count <= 0:
                return 0
            first = self._next_id
            self._next_id += count
            self._thread_count += count  # reserved here; given back below if a start fails
        # The lock is not held while starting: a new worker must not wait for
        # the rest of its batch before it can begin taking requests.
        started = 0
        for wid in range(first, first + count):
            # The low-level call starts a thread in about a third of the time
            # threading.Thread takes (72 us against 210 us measured).
            try:
                handle = _thread.start_joinable_thread(lambda wid=wid: self._worker_main(wid), daemon=True)
            except RuntimeError:  # the system refused another thread
                break
            self._handles[wid] = handle
            started += 1
        if started < count:
            with self._lock:
                self._thread_count -= count - started
        return started

    def _worker_main(self, wid):
        try:
            _block_stop_signals()
            if _set_thread_name is not None:
                _set_thread_name(f"baemax-worker-{wid}")
            worker = _Worker(self, wid)
            self._workers[wid] = worker
            if not self._running:  # stop() ran while this thread was starting
                worker.stopping = True
            self._loop(worker)
        except BaseException:
            if self._running:
                traceback.print_exc()
        finally:
            self._workers.pop(wid, None)
            if self._running:
                self._handles.pop(wid, None)
            with self._lock:
                self._thread_count -= 1

    def _retire(self, worker) -> bool:
        """An idle worker asks to exit; allowed while above min_threads."""
        with self._lock:
            if self._running and self._thread_count > self.min_threads:
                worker.stopping = True
                self._workers.pop(worker.wid, None)
                return True
        return False

    def _loop(self, w):
        poll = w.poll
        conns = w.conns
        lfd = w.lfd
        wfd = w.wfd
        idle = w.idle_poll
        while True:
            w.busy = False
            if w.retire:
                return  # the pool is being made smaller; this thread holds no request here
            try:
                events = poll(idle, 1)
            except (OSError, ValueError):
                return  # the epoll set was closed: the server is gone
            if not events:
                if self._retire(w):
                    return
                continue
            w.busy = True
            fd = events[0][0]
            if fd == lfd:
                self._accept(w, conns)
                continue
            if fd == wfd:
                if w.stopping:
                    return
                continue
            conn = conns[fd]
            if conn is None:
                continue
            conn.active = True
            try:
                _serve(w, conn)
            except Exception:
                traceback.print_exc()
                _close(w, conn)
            if w.stopping:
                return

    def _accept(self, w, conns):
        """Take every connection that is waiting (up to a batch), then re-arm the listener.

        Accepting only one per turn starves new clients on a busy server: the
        listener would then wait behind every queued request before its next
        turn (measured: seconds of delay for new connections at saturation).
        """
        accept = w.accept
        for _ in range(128):
            try:
                fd, addr = accept()
            except BlockingIOError:
                break  # the backlog is empty
            except OSError:
                if w.stopping:
                    return
                time.sleep(0.05)  # out of file descriptors or similar: do not spin
                break
            try:
                sock = _RawSocket(w.family, socket.SOCK_STREAM, 0, fd)
            except OSError:
                os.close(fd)
                continue
            try:
                sock.setblocking(False)
                if fd >= len(conns):
                    with self._lock:
                        if fd >= len(conns):
                            conns.extend([None] * (fd + 1024 - len(conns)))
                conns[fd] = _Conn(sock, fd, addr, monotonic())
                w.register(fd, w.flags)
            except (OSError, ValueError):
                if fd < len(conns):
                    conns[fd] = None
                sock.close()
        try:
            w.modify(w.lfd, w.flags)
        except (OSError, ValueError):
            pass  # the listener was closed: the server is stopping

    # -- supervisor -----------------------------------------------------------

    def _supervise(self):
        """Housekeeping thread: grows the pool under pressure, closes dead connections."""
        _block_stop_signals()
        stop = self._stop_evt
        last_reap = monotonic()
        if not self._adaptive or self.max_threads <= self.min_threads:
            while not stop.wait(1.0):
                self._reap_safely(monotonic())
            return
        # An epoll set can itself be polled: it is readable while it holds an
        # event that no worker has taken. Blocking on it means this thread
        # sleeps while the server is idle and wakes the moment work arrives.
        probe = select.poll()
        probe.register(self._ep.fileno(), select.POLLIN)
        queued = probe.poll
        pause = 0.001
        while not stop.is_set():
            try:
                waiting = queued(250)
                if stop.is_set():
                    return
                if waiting:
                    # A free worker takes an event within microseconds, so look
                    # again after a short pause. Still there: nobody is free.
                    time.sleep(pause)
                    outcome = self._grow_if_stuck() if queued(0) else 0
                    self._shrink_if_saturated()
                    # Look less often while there is nothing to do, so this
                    # thread stays cheap under steady load.
                    pause = 0.001 if outcome else min(pause * 2, 0.008)
                else:
                    pause = 0.001
            except (OSError, ValueError):
                return  # the epoll set was closed: the server is stopping
            except Exception:
                traceback.print_exc()
                time.sleep(0.05)
            now = monotonic()
            if now - last_reap >= 1.0:
                last_reap = now
                self._reap_safely(now)

    def _reap_safely(self, now):
        try:
            self._reap(now)
        except Exception:
            traceback.print_exc()

    def _accept_backlog(self) -> int:
        """Connections that have arrived but have not been accepted yet (Linux)."""
        try:
            info = self._lsock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 28)
            return int.from_bytes(info[24:28], sys.byteorder)  # tcp_info.tcpi_unacked
        except (OSError, AttributeError, ValueError):
            return 0

    def _grow_if_stuck(self) -> int:
        """Work is queued and nobody took it. Add threads if the workers are blocked.

        Returns 1 when threads were added, -1 when earlier ones are still
        starting (look again soon), 0 when more threads are not the answer.
        """
        total = self._thread_count
        if total >= self.max_threads:
            return 0
        workers = list(self._workers.values())
        if len(workers) < total:
            return -1
        for worker in workers:
            if not worker.busy:
                return 0  # someone is free and will take it
        # How much CPU do the current threads use? A longer look once the pool
        # is big enough for the answer to steer the size of the step.
        cpu, wall = time.process_time(), monotonic()
        time.sleep(0.0005 if total < 16 else 0.002)
        used = (time.process_time() - cpu) / (monotonic() - wall)
        budget = self.cpu_target * self._cpus
        if used >= budget:
            return 0  # the cores are full: a new thread adds switching, not throughput
        blocked = 0
        for worker in workers:
            if _thread_blocked(worker.native_id):
                blocked += 1
        if blocked * 4 < len(workers):
            return 0  # busy computing, not waiting: more threads would not help
        # One thread per connection is the most that can ever be used.
        connections = self._accept_backlog()
        for conn in list(self._conns):
            if conn is not None:
                connections += 1
        limit = min(self.max_threads, connections + 1)
        # Size the step from the CPU in use. With the same kind of work, k times
        # the threads use k times the CPU, so grow to where that reaches the
        # budget, not past it. Threads that only wait use almost no CPU, and
        # then the pool simply quadruples.
        factor = min(4.0, budget / max(used, 0.01))
        step = min(max(1, int(total * factor) - total), limit - total)
        return 1 if step > 0 and self._spawn(step) > 0 else 0

    def _shrink_if_saturated(self):
        """Retire some threads while the process is using all of its cores.

        More runnable threads than cores do not add throughput. They only
        queue for the CPU, and the kernel then makes single threads wait very
        long (measured: one request stuck for over a second while the server
        as a whole ran at full speed). Requests wait more fairly in the epoll
        queue than threads do in the run queue.
        """
        now = monotonic()
        last_wall, last_cpu = self._cpu_mark
        if now - last_wall < 0.05:
            return
        cpu = time.process_time()
        self._cpu_mark = (now, cpu)
        total = self._thread_count
        full = min(0.99, self.cpu_target + 0.07) * self._cpus
        if last_wall == 0.0 or (cpu - last_cpu) / (now - last_wall) < full or total <= self.min_threads:
            self._hot = 0
            return
        self._hot += 1
        if self._hot < 2:  # two samples in a row, so a short spike does not count
            return
        self._hot = 0
        surplus = min(total - self.min_threads, max(1, total // 10))
        workers = self._workers
        for wid in sorted(workers, reverse=True)[:surplus]:  # the newest threads go first
            worker = workers.get(wid)
            if worker is not None:
                worker.retire = True

    def _reap(self, now):
        """Close connections that have been silent for too long."""
        keepalive = self.keepalive_timeout
        stall = self.read_timeout
        for conn in list(self._conns):
            if conn is None or conn.active:
                continue
            between_requests = conn.state == 0 and not conn.buf
            limit = keepalive if between_requests else stall
            expired = now - conn.last > limit
            if not expired and conn.state == 0 and conn.buf:
                expired = now - conn.began > stall  # a head that trickles in forever
            if expired:
                # Not close(): shutdown makes the socket readable, so a worker
                # picks it up through the normal path and closes it safely.
                try:
                    conn.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

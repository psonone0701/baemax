"""Where does the time of one request go?  (single thread, in-process)

    python bench/profile_request.py

Times each stage of handling `GET /json` on its own. The syscall stages use a
real connected socket pair and a real epoll set, so they include the kernel.
"""
import select, socket, time
from baemax import Baemax
from baemax import server as srv
from baemax._request import Request

N = 200_000
app = Baemax()

@app.get("/json")
def json_view():
    return {"message": "Hello, World!", "n": 1, "items": [1, 2, 3]}

RAW = b"GET /json HTTP/1.1\r\nHost: 127.0.0.1:8000\r\nAccept: */*\r\nUser-Agent: loadgen\r\n\r\n"
HEAD = RAW[:-4]

def bench(label, fn, n=N):
    fn(1000)
    best = min(fn(n) for _ in range(3))
    print(f"{label:52} {best / n * 1e6:6.2f} us")
    return best / n * 1e6

def t_parse(n):
    parse = srv.parse_head; t = time.perf_counter()
    for _ in range(n): parse(HEAD)
    return time.perf_counter() - t

def t_find(n):
    t = time.perf_counter()
    for _ in range(n): RAW.find(b"\r\n\r\n"); RAW[:70]
    return time.perf_counter() - t

method, target, version, headers = srv.parse_head(HEAD)
def t_request(n):
    t = time.perf_counter()
    for _ in range(n): Request(method, target, headers, b"", ("127.0.0.1", 1))
    return time.perf_counter() - t

dispatch = app._get_dispatcher().handle
def t_dispatch(n):
    req = Request(method, target, headers, b"", ("127.0.0.1", 1)); t = time.perf_counter()
    for _ in range(n): dispatch(req)
    return time.perf_counter() - t

def t_response_bytes(n):
    line = "HTTP/1.1 200 OK\r\n"; date = "Mon, 30 Nov 2026 10:00:00 GMT"; body = b'{"message":"Hello, World!","n":1,"items":[1,2,3]}'
    t = time.perf_counter()
    for _ in range(n):
        extra = f"Content-Type: application/json\r\n"
        head = f"{line}Content-Length: {len(body)}\r\nDate: {date}\r\n{extra}\r\n".encode("latin-1")
        head + body
    return time.perf_counter() - t

class FakeSock:
    def send(self, data): return len(data)
class FakeWorker:
    def __init__(self):
        self.dispatch = dispatch; self.status_lines = {}; self.date_ts = 0; self.date = ""
        self.stopping = False; self.access_log = False; self.write_timeout = 30.0
def t_whole_python(n):
    w = FakeWorker(); conn = srv._Conn(FakeSock(), 0, ("127.0.0.1", 1), 0.0)
    parse, handle = srv.parse_head, srv._handle; t = time.perf_counter()
    for _ in range(n):
        m, tg, v, h = parse(HEAD); handle(w, conn, m, tg, v, h, b"")
    return time.perf_counter() - t

a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
tcp_l = socket.socket(); tcp_l.bind(("127.0.0.1", 0)); tcp_l.listen(1)
tcp_c = socket.create_connection(tcp_l.getsockname()); tcp_s, _ = tcp_l.accept()
for s_ in (tcp_c, tcp_s): s_.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
tcp_s.setblocking(False)
ep = select.epoll(); FLAGS = select.EPOLLIN | select.EPOLLONESHOT; ep.register(tcp_s.fileno(), FLAGS)
RESP = b"HTTP/1.1 200 OK\r\nContent-Length: 49\r\nDate: Mon, 30 Nov 2026 10:00:00 GMT\r\nContent-Type: application/json\r\n\r\n" + b"x" * 49

def t_syscalls(n):
    """The 4 syscalls of one request on loopback TCP: epoll_wait, recv, send, epoll_ctl.
    The client side (send request, read response) is included, as in any loopback benchmark."""
    poll, modify, recv, send, fd = ep.poll, ep.modify, tcp_s.recv, tcp_s.send, tcp_s.fileno()
    csend, crecv = tcp_c.send, tcp_c.recv
    t = time.perf_counter()
    for _ in range(n):
        csend(RAW)
        poll(None, 1); recv(65536); send(RESP); modify(fd, FLAGS)
        crecv(65536)
    return time.perf_counter() - t

def t_client_only(n):
    csend, crecv, recv, send = tcp_c.send, tcp_c.recv, tcp_s.recv, tcp_s.send
    tcp_s.setblocking(True); t = time.perf_counter()
    for _ in range(n):
        csend(RAW); recv(65536); send(RESP); crecv(65536)
    d = time.perf_counter() - t; tcp_s.setblocking(False); return d

print(f"GET /json, one thread, {N} iterations each\n")
print("Python side")
find = bench("  find end of head + slice", t_find)
parse = bench("  parse request line and headers", t_parse)
reqo = bench("  build the Request object", t_request)
disp = bench("  route + call handler + JSON-encode + Response", t_dispatch)
resp = bench("  build response bytes", t_response_bytes)
whole = bench("  all of the above as the server runs it", t_whole_python)
print("\nKernel side (loopback TCP, includes the client's own send/recv)")
four = bench("  epoll_wait + recv + send + epoll_ctl + client", t_syscalls, 100_000)
two = bench("  recv + send + client (no epoll)", t_client_only, 100_000)
print(f"\n  -> the two epoll calls cost about {four - two:.2f} us of that")
print(f"\nPython side total {whole:.2f} us; socket work {four:.2f} us (shared with the client in this test)")

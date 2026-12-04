"""Does the request path scale with threads?  (no network, no load generator)

Runs the whole Python side of a request (parse the head, build the Request,
route, call the handler, build the response bytes) in N threads at once and
compares the per-thread speed with a single thread. A value near N means the
threads do not get in each other's way. A value near 1 means they are fighting
over a shared object.

    python bench/scaling_check.py            # 1 vs 4 threads
    python bench/scaling_check.py 3          # 1 vs 3 threads
"""
import sys
import threading
import time

import baemax
from baemax import Baemax, Blueprint, g, request
from baemax import server as srv

N = 60_000


class Pool:
    """Stands in for a user's long-lived shared object (a connection pool)."""

    def __init__(self):
        self.size = 10

    def get(self):
        return self.size


def build_app():
    app = Baemax()
    app.state.pool = Pool()
    plain_pool = Pool()  # NOT marked shared, for comparison

    @app.get("/")
    def text():
        return "Hello, World!"

    @app.get("/json")
    def json_view():
        return {"message": "Hello, World!", "n": 1, "items": [1, 2, 3]}

    @app.get("/users/<int:user_id>")
    def user(user_id):
        return {"id": user_id, "q": request.args.get("q"), "ua": request.headers.get("user-agent")}

    @app.post("/echo")
    def echo():
        return request.get_json()

    @app.get("/g")
    def use_g():
        g.user = "x"
        return g.get("user")

    @app.get("/state")
    def use_state():
        return str(app.state.pool.get())

    @app.get("/plain-global")
    def use_plain():
        return str(plain_pool.get())

    def logged(func):
        def wrapper(*args, **kwargs):
            return func(*args, **kwargs)
        return wrapper

    @app.get("/decorated")
    @logged
    def decorated():
        return "ok"

    api = Blueprint("api", url_prefix="/api")

    @api.before_request
    def check():
        return None

    @api.get("/items/<int:item_id>")
    def item(item_id):
        return {"item": item_id}

    app.register_blueprint(api)

    try:
        from pydantic import BaseModel

        from baemax import Depends

        class Item(BaseModel):
            name: str
            price: float
            tags: list[str] = []

        def get_settings():
            return {"currency": "INR"}

        def get_db(settings=Depends(get_settings)):
            yield settings

        @app.post("/items/<int:item_id>", status_code=201)
        def create_item(item_id: int, item: Item, notify: bool = False, db=Depends(get_db)) -> Item:
            return item

        @app.get("/search")
        def search(q: str, page: int = 1):
            return {"q": q, "page": page}
    except ImportError:
        pass
    return app


def with_hooks(app):
    @app.before_request
    def before():
        g.start = 1

    @app.after_request
    def after(resp):
        resp.headers["X-Served-By"] = "baemax"
        return resp

    @app.middleware
    def passthrough(req, call_next):
        return call_next(req)


def with_builtin_middleware(app):
    import os

    from baemax.middleware import CORS, GZip, ProxyHeaders, RequestID, RequestLogger, SecurityHeaders, Sessions

    app.add_middleware(ProxyHeaders())
    app.add_middleware(RequestID())
    app.add_middleware(RequestLogger(stream=open(os.devnull, "w")))
    app.add_middleware(CORS(allow_origins=["https://app.example.com"]))
    app.add_middleware(GZip(minimum_size=2000))
    app.add_middleware(SecurityHeaders())
    app.add_middleware(Sessions("a-secret-key-of-enough-length"))


class FakeSock:
    def send(self, data):
        return len(data)


class FakeWorker:
    """The parts of a server worker that _handle() uses, without a socket."""

    def __init__(self, app):
        self.dispatch = app._get_dispatcher().handle
        self.status_lines = {}
        self.date_ts = 0
        self.date = ""
        self.stopping = False
        self.access_log = False
        self.write_timeout = 30.0


def request_bytes(method, path, body=b""):
    head = f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:8000\r\nUser-Agent: bench\r\nAccept: */*\r\n"
    if body:
        head += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
    return head.encode() + b"\r\n" + body


def make_job(app, raw):
    end = raw.find(b"\r\n\r\n")
    head, body = raw[:end], raw[end + 4:]

    def job(results, index):
        worker = FakeWorker(app)
        conn = srv._Conn(FakeSock(), 0, ("127.0.0.1", 1), 0.0)
        parse, handle = srv.parse_head, srv._handle
        start = time.perf_counter()
        for _ in range(N):
            method, target, version, headers = parse(head)
            handle(worker, conn, method, target, version, headers, body)
        results[index] = time.perf_counter() - start

    return job


def measure(job, threads):
    best = None
    for _ in range(3):
        results = [0.0] * threads
        ts = [threading.Thread(target=job, args=(results, i)) for i in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        avg = sum(results) / threads
        best = avg if best is None else min(best, avg)
    return best


def main():
    threads = int(sys.argv[1]) if len(sys.argv) > 1 else 4
    print(f"Python {sys.version.split()[0]}  GIL enabled: {baemax.gil_enabled()}  "
          f"comparing 1 thread with {threads} threads, {N} requests each")
    print(f"{'route':32} {'1 thread':>10} {str(threads) + ' threads':>12} {'scaling':>9}")
    app = build_app()
    hooked = build_app()
    with_hooks(hooked)
    stacked = build_app()
    with_builtin_middleware(stacked)
    cases = [
        ("GET / (text)", app, request_bytes("GET", "/")),
        ("GET /json", app, request_bytes("GET", "/json")),
        ("GET /users/7?q=x (params)", app, request_bytes("GET", "/users/7?q=x")),
        ("POST /echo (json body)", app, request_bytes("POST", "/echo", b'{"name":"baemax","tags":["a","b"],"n":42}')),
        ("GET /g (uses g)", app, request_bytes("GET", "/g")),
        ("GET /state (app.state obj)", app, request_bytes("GET", "/state")),
        ("GET /plain-global (unmarked)", app, request_bytes("GET", "/plain-global")),
        ("GET /decorated", app, request_bytes("GET", "/decorated")),
        ("GET /api/items/5 (blueprint)", app, request_bytes("GET", "/api/items/5")),
        ("GET /nope (404)", app, request_bytes("GET", "/nope")),
        ("GET /json + hooks + middleware", hooked, request_bytes("GET", "/json")),
        ("GET /json + 7 built-in middleware", stacked, request_bytes("GET", "/json")),
        ("GET /search?q=x&page=2 (typed)", app, request_bytes("GET", "/search?q=x&page=2")),
        ("POST /items/7 (pydantic + deps)", app, request_bytes(
            "POST", "/items/7?notify=true", b'{"name":"pen","price":2.5,"tags":["a","b"]}')),
    ]
    worst = None
    for name, target_app, raw in cases:
        job = make_job(target_app, raw)
        time.sleep(3)  # let the CPU cool so every case starts from the same clock speed
        one = measure(job, 1)
        many = measure(job, threads)
        scaling = threads * one / many
        worst = scaling if worst is None else min(worst, scaling)
        print(f"{name:32} {one / N * 1e6:7.2f} us {many / N * 1e6:9.2f} us {scaling:8.2f}x")
    print(f"worst scaling: {worst:.2f}x of an ideal {threads}.00x")


if __name__ == "__main__":
    main()

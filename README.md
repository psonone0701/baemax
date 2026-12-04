# baemax

A web framework for free-threaded Python (the builds without the GIL, `python3.14t`).

It looks like Flask and has the typed parameters, Pydantic models, dependency
injection and built-in middleware people know from FastAPI. There is no `async`
and no `await`: every handler is a plain function that is allowed to block.
Requests run on real threads, and without the GIL those threads run in parallel
on every core, inside one process.

```python
from baemax import Baemax, request

app = Baemax(__name__)

@app.get("/hello/<name>")
def hello(name):
    return {"hello": name, "lang": request.args.get("lang", "en")}

app.run(port=8000)
```

Status: version 0.1, built on 2026-11-30. It is tested (97 tests) and measured,
but it is new and has not run in production.

## Install and run

```bash
git clone https://github.com/psonone0701/baemax.git && cd baemax
uv python install 3.14t                 # the free-threaded build
uv venv --python 3.14t .venv
uv pip install --python .venv/bin/python -e ".[dev]"

.venv/bin/python examples/api.py        # a small REST API with SQLite
.venv/bin/python -m baemax examples.hello:app --port 8000
.venv/bin/python -m pytest              # tests
```

The core has no dependencies. Pydantic (`baemax[pydantic]`) and Jinja2
(`baemax[templates]`) are optional. baemax also runs on a normal Python with
the GIL, but then only one thread runs Python code at a time; the startup
banner tells you which case you are in.

## What is in it

**Routing**: Flask rules (`/users/<int:id>`, `<float:x>`, `<uuid:u>`,
`<path:rest>`), `@app.get/post/put/patch/delete`, blueprints with a URL prefix
and their own hooks, `url_for`, automatic HEAD and OPTIONS, 405 with `Allow`.

**Request and response**: a global `request` (`args`, `form`, `files`, `json`,
`headers`, `cookies`, `body`) and `g`. Return a str, bytes, dict, list, tuple
`(body, status, headers)`, a Pydantic model, a dataclass, a `Response`, or a
generator to stream.

**Typed parameters, Pydantic, dependency injection**:

```python
from pydantic import BaseModel
from baemax import Depends, Query

class Item(BaseModel):
    name: str
    price: float

def get_db():
    db = connect()
    try:
        yield db          # the code after yield runs when the request is done
    finally:
        db.close()

@app.post("/items/<int:item_id>", status_code=201)
def create(item_id: int, item: Item, notify: bool = False,
           page: int = Query(1, ge=1), db=Depends(get_db)) -> Item:
    ...
    return item
```

A parameter named in the URL is the path value; a Pydantic model (or dataclass,
dict, list of models) is the JSON body; `Depends(f)` is a dependency; `Request`
is the request; `Query()`, `Header()`, `Cookie()`, `Form()`, `File()`, `Body()`
say so explicitly; anything else is a query parameter. Bad input gives a 422
with every problem listed. A `-> Model` return annotation (or
`response_model=`) validates and filters the output.
`app.dependency_overrides[get_db] = fake` swaps a dependency in tests.

**Middleware**: any function `(request, call_next) -> response`, plus a
built-in set in `baemax.middleware`:

```python
from baemax.middleware import CORS, ErrorHandler, GZip, RequestID, RequestLogger

app.add_middleware(RequestID())                      # request.id, X-Request-ID
app.add_middleware(RequestLogger())                  # one line per request
app.add_middleware(ErrorHandler(on_error=report))    # log + JSON 500, optional callback
app.add_middleware(CORS, allow_origins=["https://app.example.com"])
app.add_middleware(GZip(minimum_size=1000))
```

| middleware | what it does | cost per request |
|---|---|---|
| `RequestLogger` | text or JSON access log, to a stream or a `logging` logger; skip paths, slow-only mode | 2.2 µs |
| `ErrorHandler` | unhandled exceptions become a JSON 500, are logged with the traceback, and can be sent to a callback; map exception classes to statuses | 0.2 µs |
| `CORS` | cross-origin headers and preflight answers | 3.4 µs with an Origin header |
| `GZip` | compresses bodies and streams for clients that accept it | 1.2 µs when not compressing |
| `Sessions` | `request.session`, a dict in a signed cookie | 0.6 µs without a cookie |
| `RequestID` | per-request id on `request.id`, `g.request_id` and a header | 2.6 µs |
| `SecurityHeaders` | nosniff, frame options, referrer policy, optional HSTS and CSP | 3.4 µs |
| `ProxyHeaders` | real client address and scheme from X-Forwarded-* of a trusted proxy | 0.6 µs |
| `TrustedHost`, `HTTPSRedirect`, `ProcessTime` | host allow-list, http to https, timing header | under 2.3 µs |

The first middleware added is the outermost (FastAPI is the other way round).
There are also `before_request`, `after_request`, `teardown_request`, and
`errorhandler(404)` / `errorhandler(SomeException)`. Error responses are JSON
by default, like FastAPI: `{"detail": "Not Found"}`.

**Startup and shutdown**:

```python
@contextlib.contextmanager
def lifespan(app):
    pool = make_pool()
    yield {"pool": pool}      # becomes app.state.pool
    pool.close()

app = Baemax(__name__, lifespan=lifespan)
```

`@app.on_startup` and `@app.on_shutdown` also exist.

**Threads instead of await**: `gather(f1, f2, f3)` runs functions at the same
time and returns their results in order; `spawn(f)` returns a future.

**Also**: static files, `send_file`, Jinja2 templates, a test client
(`app.test_client()`), a WSGI interface, graceful shutdown on Ctrl-C/SIGTERM.

## How it works

*Server.* All worker threads wait on one epoll set. Each connection is
registered one-shot, so the kernel gives a readable connection to exactly one
thread. There is no accept thread, no queue and no lock on the request path. A
request that has only partly arrived is parked on its connection, so idle
keep-alive connections and slow clients never hold a thread; only a request
that is inside a handler does.

*Thread pool.* It starts with one thread per CPU. A supervisor thread sleeps on
the epoll set itself and wakes the moment work is queued that no worker has
taken. If that lasts a millisecond and the workers are blocked (waiting on a
database, a lock, a sleep), it adds threads. The size of each step comes from
the CPU the current threads use, so growth stops near 90% of the cores
(`cpu_target`), and while the CPU is full threads are retired again. Threads
that are computing never trigger growth. The reason for the CPU limit is
measured below: more runnable threads than cores add no throughput, and the
kernel then makes single threads wait very long.

*Share nothing per request.* This is the part that matters most on no-GIL
Python. Threads do run in parallel, but an object that many threads touch at the
same moment still has one reference count, and the cores fight over it. So each
worker thread has its own routing table, its own copies of the handler and hook
functions, its own middleware functions, its own JSON encoder and decoder, and
its own references to the Pydantic validators. A new thread gets its tables
from a template in a few microseconds and copies a handler only when it first
serves that route, so starting a thread costs the same in a 5-route app and a
500-route app. Nothing on the request path creates a reference cycle either,
because on this build a garbage collection pauses every thread.

## Measurements

Machine: laptop, Intel i5-8250U (4 cores / 8 threads), Linux, CPython 3.14.8.
The server is pinned to 3 cores and the load generator (`bench/loadgen.c`) to
the 4th.

**Read this first.** This laptop slows down when it gets warm: after a rest it
runs 3 cores at 3,400 MHz for about 17 seconds, then drops to 2,600 MHz, and
lower after minutes of load (`bench/heat.py`). A server measured first, while
the machine is cool, looks up to 40% better than it is. The comparison below
therefore uses `bench/fair.py`: every number is taken after 20 seconds of the
same load, the servers take turns, and the clock speed is recorded (2,400 to
2,600 MHz for every row). Tables further down that say "single runs" were not
taken this way and are good for their shape, not their last digit.

**baemax against FastAPI, same 3 cores** (`python bench/fair.py`, mean of two
alternating rounds, zero errors):

| route | baemax, 1 process | FastAPI + uvicorn, 3 workers | ratio |
|---|---|---|---|
| JSON | 87,852 rps | 15,085 | 5.8x |
| URL parameter + query | 68,851 | 10,808 | 6.4x |
| Pydantic body + dependency | 50,396 | 7,117 | 7.1x |
| API call (below), 100 clients | 17,558 rps, p99 8 ms | 7,780 rps, p99 14 ms | 2.3x |
| API call (below), 500 clients | 17,415 rps, p99 34 ms | 7,090 rps, p99 100 ms | 2.5x |

The "API call" is what most real endpoints look like: check a query parameter,
wait 5 ms for a database (a sleep stands in for it), build 20 rows and return
them through a Pydantic model. The lead is smaller there, and the profile shows
why: of the 128 µs of CPU that request costs in baemax, 100 µs is the handler's
own work (building the rows 20 µs, validating 45 µs, encoding 34 µs). When the
framework is the small part, a faster framework matters less. If the real
bottleneck is the database, every framework waits on it equally.

Flask with gunicorn (3 workers) was measured only in earlier single runs, at
5,000 to 7,000 rps on the first three routes.

**The request path alone, 1 thread against 4** (`python bench/scaling_check.py`,
no network): every route, including decorated handlers, blueprints, hooks, the
404 path and Pydantic with dependencies, scales between 3.60x and 3.91x. The
ceiling on this CPU is 3.97x. With seven built-in middleware stacked it is
3.42x, because the request logger's threads all write to one stream.

**The same code with and without the GIL** (`python bench/run.py scaling`,
single runs):

| threads | no-GIL, URL parameter route | with GIL, URL parameter route |
|---|---|---|
| 1 | 35,609 rps | 29,945 |
| 2 | 53,023 | 25,512 |
| 3 | 65,867 | 17,967 |

With the GIL, adding threads makes it slower. Without it, 3 threads give about
2.0x here, which is what the machine gives when all four cores are busy: a bare
Python loop on 3 cores reaches 2.01x under the same conditions
(`bench/ceiling.py`).

**The thread pool under a burst.** Old and new pool code were run alternately
on a cold server:

| burst | original pool | pool now |
|---|---|---|
| 256 clients, each request waits 50 ms: p99 | 161 ms | 82 ms |
| API call, 200 clients: worst request in 4 runs | 1.2 to 3.0 s | 38 to 49 ms |
| API call, 500 clients: worst request in 4 runs | 0.2 to 3.8 s | 72 to 78 ms |
| API call, 200 clients: threads / throughput | 194 / 24,199 rps | 98 / 20,399 rps |

The second and third rows are the CPU limit at work. Before, a burst left the
pool with one thread per client; once the CPU was full, 200 runnable threads
shared 3 cores and the kernel's per-thread fairness left some thread waiting in
the run queue for seconds, while the server as a whole ran at full speed. Now
the pool stops near 90% CPU, which costs 4 to 16% of peak throughput and removes
those stalls. `Server(cpu_target=...)` moves the trade, `threads=N` fixes the
pool size.

**Blocking handlers** (`python bench/blocking.py`, single runs with
`max_threads=4096`, each request sleeps 50 ms):

| clients waiting at once | ideal | measured | p99 | threads | memory |
|---|---|---|---|---|---|
| 256 | 5,120 rps | 5,008 | 51.5 ms | 309 | 188 MB |
| 1,000 | 20,000 | 19,428 | 53.4 ms | 1,121 | 545 MB |
| 2,000 | 40,000 | 38,561 | 53.8 ms | 2,164 | 1,000 MB |

Connections that are open but idle hold no thread: 10,000 idle keep-alive
connections added 48 MB and cost no throughput (`python bench/realworld.py idle`).

**Where one request's time goes** (`python bench/profile_request.py`, GET /json):
parsing the head 2.1 µs, routing + handler + JSON 2.2 µs, everything else in
Python 2.0 µs, in total 6.3 µs. The four system calls of a request cost more
than that.

## Writing code that scales without the GIL

Measured on CPython 3.14t, 4 threads on 4 cores. "Scaling" is how much more
work 4 threads did than 1; 4.0x is perfect and below 1.0x means 4 threads were
slower than one.

| what every thread does | 1 thread | 4 threads | scaling |
|---|---|---|---|
| use its own objects and local variables | 47 ns | 50 ns | 3.8x |
| call a module-level function or create an instance | 55 ns | 57 ns | 3.9x |
| read a module-level dict, list, tuple or bytes | 73 ns | 583 ns | 0.5x |
| call a method on one shared object (`pool.get()`) | 69 ns | 545 ns | 0.5x |
| the same after `baemax.shared(pool)` | 60 ns | 61 ns | 4.0x |
| take a function out of a dict and call it | 77 ns | 549 ns | 0.6x |
| Flask-style request proxy on a context variable | 222 ns | 1,215 ns | 0.7x |
| baemax `request` proxy | 126 ns | 129 ns | 3.9x |
| `json.dumps(small_dict)` | 2,187 ns | 3,116 ns | 2.8x |
| one JSON encoder per thread (what baemax does) | 864 ns | 894 ns | 3.9x |
| `Model.model_validate_json(data)` | 1,632 ns | 2,970 ns | 2.2x |
| per-thread reference to the validator (what baemax does) | 1,056 ns | 1,277 ns | 3.3x |
| raise and catch an exception | 238 ns | 971 ns | 1.0x |

What to do with this in your own code:

- Put long-lived shared objects in `app.state` (`app.state.pool = ...`) or wrap
  them in `baemax.shared(obj)`. That turns on deferred reference counting, so
  reading them from many threads stops costing anything. Only for objects that
  live as long as the process.
- Keep per-thread things per thread: one database connection, one HTTP session
  or one compiled helper per thread (`threading.local`).
- Do not use exceptions for normal control flow in hot handlers.
- Avoid objects that point at each other on the request path.

## Three design questions

**Would a C++ core make it faster?** Some, not much. Of the roughly 23 µs of
CPU a small request costs, 6.3 µs is Python code that C++ could shrink to maybe
2 µs. The rest is the kernel's socket work, which stays. That is about 15 to
20% on trivial endpoints and around 3% on the API call above. The price would
be compiled wheels for every platform (the free-threaded build has no stable
ABI in 3.14) and memory-safety risk in the code that parses untrusted input.
Worth revisiting as an optional accelerator, not as the core.

**Would C++ threads be faster than Python threads?** No. A Python thread is an
ordinary OS thread, the same kind `std::thread` creates, and a handler runs the
same Python code at the same speed in either. Native code could only take over
reading, parsing and writing, which is the previous question.

**Would multiplexing user threads onto OS threads (like Go) help?** baemax
already multiplexes connections onto threads; only a request that is inside a
handler holds one. Suspending a handler in the middle needs either `async` or
greenlet-style stack switching with every blocking library patched. It would
not speed up CPU work at all. For waiting, OS threads keep up (table above):
their real cost is memory, about 0.45 MB per thread on the free-threaded build
(a thread costs 0.16 MB there before it does anything, against 0.02 MB with the
GIL). So threads are fine for hundreds to a few thousand requests waiting at
once, and the wrong tool for tens of thousands of long-lived connections that
each hold a handler open.

## Not there yet

- The built-in server needs Linux (epoll). Elsewhere, run the app under any
  WSGI server: a Baemax app is a WSGI callable.
- No TLS and no HTTP/2: put a reverse proxy in front.
- No WebSockets.
- No OpenAPI / Swagger page generated from the typed routes.
- No rate limiting helper.
- Request bodies are held in memory (limit `max_body_size`, default 16 MB).
- Generator dependencies are cleaned up when the handler returns, before a
  streamed body is sent.
- Routes must be registered before `app.run()`.
- A C extension that is not ready for free threading switches the GIL back on
  when it is imported. The startup banner warns when that has happened.

## Layout

```
src/baemax/
  server.py      the threaded epoll HTTP/1.1 server and the adaptive pool
  app.py         Baemax, Blueprint, and the per-thread Dispatcher
  routing.py     URL rules, the route template and the per-thread lookup
  inject.py      typed parameters, Depends, Pydantic
  middleware.py  the built-in middleware
  _request.py / _response.py / http.py / jsonx.py
  _state.py      the request proxy and g
  _ft.py         free-threading helpers: shared(), replicate()
  helpers.py     files, templates, gather / spawn
  testing.py     the test client
bench/
  loadgen.c         the load generator
  fair.py           heat-controlled comparison with FastAPI
  heat.py           how much this machine slows down when warm
  scaling_check.py  does the request path scale with threads
  burst.py, blocking.py, realworld.py, run.py, profile_request.py, ceiling.py
tests/              97 tests, including the server over real sockets
```

## License

MIT. See [LICENSE](LICENSE).

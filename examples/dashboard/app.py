"""baemax demo dashboard: a web page that exercises every feature and shows the logs live.

    cd ~/Downloads/baemax
    .venv/bin/python examples/dashboard/app.py        # then open http://127.0.0.1:8000

The terminal shows the same logs as the page: access lines, app messages and
tracebacks. Use --port to change the port.
"""
import collections
import contextlib
import json
import logging
import os
import sqlite3
import sys
import threading
import time

from pydantic import BaseModel, Field

import baemax
from baemax import Baemax, Depends, Query, Server, abort, g, gather, request, send_file
from baemax.middleware import ErrorHandler, GZip, RequestID, RequestLogger, Sessions

HERE = os.path.dirname(os.path.abspath(__file__))
STARTED = time.time()


# -- logging: everything goes to the terminal AND to a ring buffer the page reads ------------

class RingBuffer(logging.Handler):
    """Keeps the last ``size`` log records so the page can show them."""

    def __init__(self, size=2000):
        super().__init__()
        self.records = collections.deque(maxlen=size)
        self.next_id = 1
        self.guard = threading.Lock()

    def emit(self, record):
        entry = {
            "time": time.strftime("%H:%M:%S", time.localtime(record.created)) + f".{int(record.msecs):03d}",
            "level": record.levelname,
            "logger": record.name,
            "thread": record.threadName,
            "message": record.getMessage(),
        }
        if record.name == "access":
            entry["access"] = json.loads(entry["message"])  # RequestLogger in json format
        if record.exc_info:
            entry["traceback"] = "".join(logging.Formatter().formatException(record.exc_info))
        with self.guard:
            entry["id"] = self.next_id
            self.next_id += 1
            self.records.append(entry)

    def since(self, after):
        with self.guard:
            return [r for r in self.records if r["id"] > after]

    def clear(self):
        with self.guard:
            self.records.clear()


ring = RingBuffer()
terminal = logging.StreamHandler(sys.stderr)
terminal.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)-12s [%(threadName)s] %(message)s"))
root = logging.getLogger()
root.setLevel(logging.INFO)
root.addHandler(terminal)
root.addHandler(ring)

log = logging.getLogger("demo")             # messages written by the handlers below
access_log = logging.getLogger("access")    # one JSON line per request (RequestLogger)


# -- models and startup ------------------------------------------------------------------------

class NoteIn(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    body: str = ""


class Note(NoteIn):
    id: int


@contextlib.contextmanager
def lifespan(app):
    log.info("startup: opening the database")
    local = threading.local()
    opened = []
    lock = threading.Lock()

    def connect():
        """One SQLite connection per worker thread."""
        if not hasattr(local, "db"):
            local.db = sqlite3.connect("file:demo?mode=memory&cache=shared", uri=True, check_same_thread=False)
            local.db.row_factory = sqlite3.Row
            with lock:
                opened.append(local.db)
        return local.db

    keeper = connect()  # the shared in-memory db lives while one connection is open
    keeper.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, title TEXT, body TEXT)")
    keeper.execute("INSERT INTO notes (title, body) VALUES ('welcome', 'created at startup')")
    keeper.commit()
    stats = {"requests": 0, "errors": 0}
    yield {"connect": connect, "stats": stats, "stats_lock": threading.Lock()}
    log.info("shutdown: closing %d database connections", len(opened))
    for db in opened:
        db.close()


app = Baemax(__name__, lifespan=lifespan)


def report(req, exc):
    """ErrorHandler callback: where you would send the error to Sentry or similar."""
    with app.state.stats_lock:
        app.state.stats["errors"] += 1


app.add_middleware(RequestID())
app.add_middleware(RequestLogger(logger=access_log, format="json", skip=("/api/logs", "/api/info")))
app.add_middleware(ErrorHandler(on_error=report))
app.add_middleware(Sessions(secret_key="demo-secret-key-change-me-0123456789"))
app.add_middleware(GZip(minimum_size=1000))


@app.middleware
def count(req, call_next):
    with app.state.stats_lock:
        app.state.stats["requests"] += 1
    return call_next(req)


def get_db():
    db = app.state.connect()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise


# -- the page and its data -----------------------------------------------------------------------

@app.get("/")
def index():
    return send_file(os.path.join(HERE, "index.html"))


@app.get("/api/info")
def info():
    stats = app.state.stats
    return {
        "baemax": baemax.__version__,
        "python": sys.version.split()[0],
        "free_threaded_build": baemax.FREE_THREADED_BUILD,
        "gil_enabled": baemax.gil_enabled(),
        "cpus": os.process_cpu_count(),
        "worker_threads": server.thread_count if server else None,
        "uptime_s": round(time.time() - STARTED, 1),
        "requests": stats["requests"],
        "errors": stats["errors"],
    }


@app.get("/api/logs")
def logs(after: int = 0):
    return {"records": ring.since(after)}


@app.post("/api/logs/clear")
def clear_logs():
    ring.clear()
    log.info("log buffer cleared")
    return {"cleared": True}


# -- feature endpoints ---------------------------------------------------------------------------

@app.get("/api/hello/<name>")
def hello(name):
    lang = request.args.get("lang", "en")
    greeting = {"en": "Hello", "hi": "Namaste", "mr": "Namaskar"}.get(lang, "Hello")
    log.info("greeting %s in %s (request %s)", name, lang, g.request_id)
    return {"message": f"{greeting}, {name}!", "lang": lang}


@app.get("/api/items")
def items(limit: int = Query(5, ge=1, le=50), q: str = ""):
    rows = [{"id": i, "name": f"item-{i}"} for i in range(1, 51) if q in f"item-{i}"]
    return {"limit": limit, "q": q, "items": rows[:limit]}


@app.post("/api/notes", status_code=201)
def create_note(note: NoteIn, db=Depends(get_db)) -> Note:
    cursor = db.execute("INSERT INTO notes (title, body) VALUES (?, ?)", (note.title, note.body))
    log.info("note %d created: %r", cursor.lastrowid, note.title)
    return Note(id=cursor.lastrowid, **note.model_dump())


@app.get("/api/notes")
def list_notes(db=Depends(get_db)) -> list[Note]:
    return [dict(row) for row in db.execute("SELECT id, title, body FROM notes ORDER BY id")]


@app.get("/api/notes/<int:note_id>")
def get_note(note_id: int, db=Depends(get_db)) -> Note:
    row = db.execute("SELECT id, title, body FROM notes WHERE id = ?", (note_id,)).fetchone()
    if row is None:
        log.warning("note %d was asked for but does not exist", note_id)
        abort(404, f"note {note_id} does not exist")
    return dict(row)


@app.delete("/api/notes/<int:note_id>")
def delete_note(note_id: int, db=Depends(get_db)):
    deleted = db.execute("DELETE FROM notes WHERE id = ?", (note_id,)).rowcount
    if not deleted:
        abort(404, f"note {note_id} does not exist")
    log.info("note %d deleted", note_id)
    return "", 204


@app.get("/api/slow")
def slow(ms: int = Query(300, ge=0, le=5000)):
    time.sleep(ms / 1000)  # blocking is fine: other requests run on other threads
    return {"slept_ms": ms, "thread": threading.current_thread().name}


def burn(n=1_500_000):
    started = time.perf_counter()
    total = 0
    for i in range(n):
        total += i * i % 7
    return {"thread": threading.current_thread().name, "ms": round((time.perf_counter() - started) * 1000, 1)}


@app.get("/api/parallel")
def parallel(tasks: int = Query(4, ge=1, le=16)):
    """The same CPU work done one after another, then all at once with gather()."""
    t0 = time.perf_counter()
    for _ in range(tasks):
        burn()
    one_by_one = time.perf_counter() - t0
    t0 = time.perf_counter()
    results = gather(*[burn for _ in range(tasks)])
    together = time.perf_counter() - t0
    speedup = one_by_one / together
    log.info("parallel: %d tasks, sequential %.0f ms, gather %.0f ms, %.2fx",
             tasks, one_by_one * 1000, together * 1000, speedup)
    return {"tasks": tasks, "sequential_ms": round(one_by_one * 1000), "gather_ms": round(together * 1000),
            "speedup": round(speedup, 2), "gil_enabled": baemax.gil_enabled(), "runs": results}


@app.get("/api/boom")
def boom():
    log.info("about to fail on purpose")
    return {"result": 1 / 0}


@app.get("/api/visits")
def visits():
    request.session["visits"] = request.session.get("visits", 0) + 1
    return {"visits": request.session["visits"], "note": "kept in a signed cookie"}


@app.get("/api/stream")
def stream():
    def chunks():
        for i in range(1, 6):
            yield f"chunk {i} of 5 at {time.strftime('%H:%M:%S')}\n"
            time.sleep(0.2)
    return baemax.Response(chunks(), mimetype="text/plain")


@app.get("/api/big")
def big():
    return {"rows": [{"id": i, "text": "the same words again and again"} for i in range(500)]}


@app.get("/api/log-levels")
def log_levels():
    log.debug("debug is below the INFO level, so it is not shown")
    log.info("an info message")
    log.warning("a warning message")
    log.error("an error message (no exception)")
    return {"logged": ["info", "warning", "error"]}


server = None

if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8000
    server = Server(app, "127.0.0.1", port)
    log.info("open http://127.0.0.1:%d in a browser", port)
    server.serve_forever()

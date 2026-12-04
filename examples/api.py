"""A small REST API showing the main baemax features.

    python3.14t examples/api.py
    curl -X POST localhost:8000/notes -H 'content-type: application/json' -d '{"title":"hi","body":"first"}'
    curl 'localhost:8000/notes?limit=5'
    curl localhost:8000/notes/1
"""
import contextlib
import sqlite3
import threading
import time

from pydantic import BaseModel, Field

from baemax import Baemax, Depends, Query, abort, request
from baemax.middleware import CORS, GZip, RequestID, RequestLogger


# -- models ----------------------------------------------------------------------

class NoteIn(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    body: str = ""


class Note(NoteIn):
    id: int


# -- startup and shutdown ----------------------------------------------------------

@contextlib.contextmanager
def lifespan(app):
    # Runs once before the first request. What it yields lands in app.state.
    connections = []
    lock = threading.Lock()
    local = threading.local()

    def connect():
        """One SQLite connection per worker thread."""
        if not hasattr(local, "db"):
            local.db = sqlite3.connect("file:notes?mode=memory&cache=shared", uri=True, check_same_thread=False)
            local.db.row_factory = sqlite3.Row
            with lock:
                connections.append(local.db)
        return local.db

    connect().execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, title TEXT, body TEXT)")
    yield {"connect": connect}
    for db in connections:      # runs once after the server has stopped
        db.close()


app = Baemax(__name__, lifespan=lifespan)


# -- dependencies --------------------------------------------------------------------

def get_db():
    db = app.state.connect()
    try:
        yield db
        db.commit()             # after the handler returned normally
    except Exception:
        db.rollback()           # the handler raised
        raise


# -- middleware ------------------------------------------------------------------------
# The first one added is the outermost: it sees the request first.

app.add_middleware(RequestID())                 # request.id and an X-Request-ID header
app.add_middleware(RequestLogger())             # one line per request on stderr
app.add_middleware(CORS, allow_origins=["http://localhost:3000"])
app.add_middleware(GZip(minimum_size=500))


@app.middleware
def timing(req, call_next):
    started = time.perf_counter()
    response = call_next(req)
    response.headers["X-Process-Time-Ms"] = f"{(time.perf_counter() - started) * 1000:.3f}"
    return response


# -- routes ------------------------------------------------------------------------------

@app.post("/notes", status_code=201)
def create_note(note: NoteIn, db=Depends(get_db)) -> Note:
    cursor = db.execute("INSERT INTO notes (title, body) VALUES (?, ?)", (note.title, note.body))
    return Note(id=cursor.lastrowid, **note.model_dump())


@app.get("/notes")
def list_notes(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
               db=Depends(get_db)) -> list[Note]:
    rows = db.execute("SELECT id, title, body FROM notes ORDER BY id LIMIT ? OFFSET ?", (limit, offset))
    return [dict(row) for row in rows]


@app.get("/notes/<int:note_id>")
def get_note(note_id: int, db=Depends(get_db)) -> Note:
    row = db.execute("SELECT id, title, body FROM notes WHERE id = ?", (note_id,)).fetchone()
    if row is None:
        abort(404, f"note {note_id} does not exist")
    return dict(row)


@app.delete("/notes/<int:note_id>")
def delete_note(note_id: int, db=Depends(get_db)):
    db.execute("DELETE FROM notes WHERE id = ?", (note_id,))
    return "", 204


@app.get("/whoami")
def whoami():
    # The Flask way still works: a global `request`, no annotations.
    return {"ip": request.remote_addr, "agent": request.headers.get("User-Agent")}


@app.errorhandler(404)
def not_found(error):
    return {"error": "not found", "detail": error.description}, 404


if __name__ == "__main__":
    app.run(port=8000)

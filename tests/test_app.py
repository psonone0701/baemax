"""Routing, requests, responses, hooks and errors, through the in-process test client."""

import contextlib
import datetime
import uuid

import pytest

from baemax import (
    Baemax, Blueprint, HTTPError, Response, abort, g, jsonify, redirect, request, url_for,
)


@pytest.fixture
def app():
    app = Baemax()
    app.testing = True
    return app


# -- routing -------------------------------------------------------------------

def test_static_and_dynamic_routes(app):
    @app.get("/")
    def index():
        return "home"

    @app.get("/users/<int:user_id>")
    def user(user_id):
        return {"id": user_id, "type": type(user_id).__name__}

    @app.get("/files/<path:name>")
    def files(name):
        return name

    @app.get("/price/<float:value>")
    def price(value):
        return {"value": value}

    @app.get("/ids/<uuid:value>")
    def ids(value):
        return {"value": str(value), "is_uuid": isinstance(value, uuid.UUID)}

    c = app.test_client()
    assert c.get("/").text == "home"
    assert c.get("/users/42").json == {"id": 42, "type": "int"}
    assert c.get("/users/abc").status_code == 404
    assert c.get("/users/-1").status_code == 404
    assert c.get("/files/a/b/c.txt").text == "a/b/c.txt"
    assert c.get("/price/1.5").json == {"value": 1.5}
    assert c.get("/price/15").status_code == 404
    some_id = "12345678-1234-5678-1234-567812345678"
    assert c.get(f"/ids/{some_id}").json == {"value": some_id, "is_uuid": True}
    assert c.get("/ids/nope").status_code == 404


def test_static_route_wins_over_parameter_and_backtracks(app):
    @app.get("/users/me")
    def me():
        return "me"

    @app.get("/users/<name>")
    def named(name):
        return f"name:{name}"

    @app.get("/users/<name>/posts")
    def posts(name):
        return f"posts:{name}"

    c = app.test_client()
    assert c.get("/users/me").text == "me"
    assert c.get("/users/bob").text == "name:bob"
    assert c.get("/users/me/posts").text == "posts:me"  # static "me" has no /posts: falls back


def test_percent_decoding_and_unicode(app):
    @app.get("/hello/<name>")
    def hello(name):
        return {"name": name, "q": request.args.get("q")}

    c = app.test_client()
    assert c.get("/hello/J%C3%BCrgen?q=a%20b+c").json == {"name": "Jürgen", "q": "a b c"}


def test_methods_405_head_and_options(app):
    @app.route("/items", methods=["GET", "POST"])
    def items():
        return request.method

    c = app.test_client()
    assert c.post("/items").text == "POST"
    r = c.delete("/items")
    assert r.status_code == 405
    assert r.headers["Allow"] == "GET, HEAD, OPTIONS, POST"
    head = c.head("/items")
    assert head.status_code == 200 and head.body == b""
    options = c.options("/items")
    assert options.status_code == 200 and "POST" in options.headers["Allow"]


def test_trailing_slash_redirect(app):
    @app.get("/docs/")
    def docs():
        return "docs"

    c = app.test_client()
    r = c.get("/docs?x=1")
    assert r.status_code == 308 and r.headers["Location"] == "/docs/?x=1"
    assert c.get("/docs/").text == "docs"


def test_bad_rules_are_rejected(app):
    with pytest.raises(ValueError):
        app.add_url_rule("no-slash", view_func=lambda: "")
    with pytest.raises(ValueError):
        app.add_url_rule("/x/<nope:y>", view_func=lambda y: "")
    with pytest.raises(ValueError):
        app.add_url_rule("/x/file-<name>.txt", view_func=lambda name: "")
    with pytest.raises(ValueError):
        app.add_url_rule("/x/<path:p>/more", view_func=lambda p: "")
    app.add_url_rule("/dup", view_func=lambda: "")
    with pytest.raises(ValueError):
        app.add_url_rule("/dup", "other", view_func=lambda: "")


def test_url_for(app):
    @app.get("/users/<int:user_id>")
    def user(user_id):
        return url_for("user", user_id=user_id + 1, page=2)

    @app.get("/files/<path:name>")
    def files(name):
        return name

    assert app.url_for("user", user_id=7) == "/users/7"
    assert app.url_for("files", name="a/b c.txt") == "/files/a/b%20c.txt"
    assert app.test_client().get("/users/7").text == "/users/8?page=2"
    with pytest.raises(KeyError):
        app.url_for("missing")
    with pytest.raises(ValueError):
        app.url_for("user")


# -- request -------------------------------------------------------------------

def test_request_data(app):
    @app.post("/echo")
    def echo():
        return {
            "args": request.args.to_dict(flat=False),
            "page": request.args.get("page", 1, type=int),
            "bad": request.args.get("bad", 9, type=int),
            "json": request.get_json(silent=True),
            "header": request.headers.get("X-Token"),
            "has": "x-token" in request.headers,
            "cookie": request.cookies.get("sid"),
            "ctype": request.mimetype,
            "length": request.content_length,
            "host": request.host,
            "url": request.url,
            "remote": request.remote_addr,
        }

    c = app.test_client()
    r = c.post("/echo?tag=a&tag=b&page=3&bad=x", json={"k": [1, 2]}, headers={"X-Token": "t"},
               cookies={"sid": "abc"}).json
    assert r["args"] == {"tag": ["a", "b"], "page": ["3"], "bad": ["x"]}
    assert r["page"] == 3 and r["bad"] == 9
    assert r["json"] == {"k": [1, 2]}
    assert r["header"] == "t" and r["has"] is True and r["cookie"] == "abc"
    assert r["ctype"] == "application/json" and r["length"] == len('{"k":[1,2]}')
    assert r["url"] == "http://testserver/echo?tag=a&tag=b&page=3&bad=x"
    assert r["remote"] == "127.0.0.1"


def test_json_errors(app):
    @app.post("/j")
    def j():
        return {"got": request.json}

    c = app.test_client()
    assert c.post("/j", data="{bad", headers={"Content-Type": "application/json"}).status_code == 400
    assert c.post("/j", data='{"a":1} x', headers={"Content-Type": "application/json"}).status_code == 400
    assert c.post("/j", data='{"a":1}').status_code == 415
    assert c.post("/j", data=' {"a":1}\n', headers={"Content-Type": "application/vnd.api+json"}).json == {"got": {"a": 1}}


def test_forms_and_uploads(app):
    @app.post("/form")
    def form():
        upload = request.files.get("doc")
        return {
            "name": request.form.get("name"),
            "tags": request.form.getlist("tag"),
            "file": None if upload is None else [upload.filename, upload.content_type, upload.read().decode()],
        }

    c = app.test_client()
    assert c.post("/form", data={"name": "a b", "tag": ["x", "y"]}).json == {
        "name": "a b", "tags": ["x", "y"], "file": None}

    boundary = "XbOuNdArY"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"name\"\r\n\r\nAsha\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"doc\"; filename=\"a;b.txt\"\r\n"
        f"Content-Type: text/plain\r\n\r\nline1\r\nline2\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    r = c.post("/form", data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert r.json == {"name": "Asha", "tags": [], "file": ["a;b.txt", "text/plain", "line1\r\nline2"]}


def test_request_outside_a_request_raises():
    import threading

    seen = []

    def probe():
        try:
            request.path
        except RuntimeError as exc:
            seen.append(str(exc))

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    assert seen and "No request is active" in seen[0]


# -- responses -----------------------------------------------------------------

def test_return_values(app):
    @app.get("/str")
    def a():
        return "text"

    @app.get("/bytes")
    def b():
        return b"raw"

    @app.get("/dict")
    def c_():
        return {"when": datetime.date(2026, 11, 30), "id": uuid.UUID(int=1), "set": {1}}

    @app.get("/list")
    def d():
        return [1, "two"]

    @app.get("/tuple2")
    def e():
        return {"created": True}, 201

    @app.get("/tuple3")
    def f():
        return "x", 202, {"X-A": "b"}

    @app.get("/tuple-headers")
    def f2():
        return "x", {"X-A": "c"}

    @app.get("/response")
    def h():
        resp = Response("custom", 418, mimetype="text/plain")
        resp.set_cookie("sid", "v 1", httponly=True, max_age=60)
        return resp

    @app.get("/jsonify")
    def i():
        return jsonify(a=1)

    @app.get("/redirect")
    def j():
        return redirect("/str")

    @app.get("/stream")
    def k():
        return (f"chunk{n}\n" for n in range(3))

    c = app.test_client()
    assert c.get("/str").content_type == "text/html; charset=utf-8"
    assert c.get("/bytes").body == b"raw"
    r = c.get("/dict")
    assert r.content_type == "application/json"
    assert r.json == {"when": "2026-11-30", "id": "00000000-0000-0000-0000-000000000001", "set": [1]}
    assert c.get("/list").json == [1, "two"]
    r = c.get("/tuple2")
    assert r.status_code == 201 and r.json == {"created": True}
    r = c.get("/tuple3")
    assert (r.status_code, r.text, r.headers["x-a"]) == (202, "x", "b")
    assert c.get("/tuple-headers").headers["X-A"] == "c"
    r = c.get("/response")
    assert r.status_code == 418 and r.content_type == "text/plain; charset=utf-8"
    assert r.headers["Set-Cookie"] == "sid=v%201; Max-Age=60; Path=/; HttpOnly"
    assert c.cookies["sid"] == "v 1"
    assert c.get("/jsonify").json == {"a": 1}
    r = c.get("/redirect")
    assert r.status_code == 302 and r.headers["Location"] == "/str"
    assert c.get("/stream").text == "chunk0\nchunk1\nchunk2\n"


def test_returning_none_is_an_error():
    app = Baemax()

    @app.get("/")
    def nothing():
        return None

    assert app.test_client().get("/").status_code == 500


def test_header_injection_is_refused(app):
    resp = Response("x")
    with pytest.raises(ValueError):
        resp.headers["X-A"] = "ok\r\nSet-Cookie: evil=1"
    with pytest.raises(ValueError):
        resp.headers["Bad Name"] = "x"
    with pytest.raises(ValueError):
        redirect("/a\r\nX: y")


# -- hooks, g, middleware ------------------------------------------------------

def test_hooks_g_and_middleware_order(app):
    calls = []

    @app.before_request
    def before():
        g.user = "asha"
        calls.append("before")

    @app.after_request
    def after(resp):
        calls.append("after")
        resp.headers["X-User"] = g.get("user", "?")
        return resp

    @app.teardown_request
    def teardown(exc):
        calls.append(f"teardown:{exc}")

    @app.middleware
    def outer(req, call_next):
        calls.append("outer-in")
        resp = call_next(req)
        calls.append("outer-out")
        resp.headers["X-Outer"] = "1"
        return resp

    @app.middleware
    def inner(req, call_next):
        calls.append("inner-in")
        resp = call_next(req)
        calls.append("inner-out")
        return resp

    @app.get("/")
    def index():
        calls.append("view")
        return g.user

    r = app.test_client().get("/")
    assert r.text == "asha" and r.headers["X-User"] == "asha" and r.headers["X-Outer"] == "1"
    assert calls == ["outer-in", "inner-in", "before", "view", "after", "inner-out", "outer-out", "teardown:None"]


def test_g_is_reset_between_requests(app):
    @app.get("/set")
    def set_():
        g.value = 1
        return "set"

    @app.get("/get")
    def get():
        return str(g.get("value", "empty")) + str(hasattr(g, "value"))

    c = app.test_client()
    c.get("/set")
    assert c.get("/get").text == "emptyFalse"


def test_before_request_can_short_circuit_and_middleware_can_block(app):
    @app.before_request
    def gate():
        if request.args.get("stop"):
            return "stopped", 403

    @app.middleware
    def block(req, call_next):
        if req.path == "/blocked":
            return {"blocked": True}, 451
        return call_next(req)

    @app.get("/")
    def index():
        return "ok"

    c = app.test_client()
    assert c.get("/").text == "ok"
    assert (c.get("/?stop=1").status_code, c.get("/?stop=1").text) == (403, "stopped")
    r = c.get("/blocked")
    assert r.status_code == 451 and r.json == {"blocked": True}


def test_decorated_handlers_keep_shared_closure_state(app):
    counter = {"calls": 0}
    hits = 0

    def counted(func):
        def wrapper(*args, **kwargs):
            counter["calls"] += 1
            return func(*args, **kwargs)
        return wrapper

    @app.get("/")
    @counted
    def index():
        nonlocal hits
        hits += 1
        return "ok"

    c = app.test_client()
    c.get("/")
    c.get("/")
    assert counter["calls"] == 2 and hits == 2


# -- errors --------------------------------------------------------------------

def test_abort_and_error_handlers(app):
    class Missing(Exception):
        pass

    @app.errorhandler(404)
    def not_found(exc):
        return {"error": "not found", "detail": exc.description}, 404

    @app.errorhandler(Missing)
    def missing(exc):
        return {"error": str(exc)}, 410

    @app.get("/abort")
    def do_abort():
        abort(404, "no such thing")

    @app.get("/teapot")
    def teapot():
        abort(418)

    @app.get("/missing")
    def raise_missing():
        raise Missing("gone")

    @app.get("/custom")
    def custom():
        abort(Response("handmade", 409))

    c = app.test_client()
    assert c.get("/abort").json == {"error": "not found", "detail": "no such thing"}
    assert c.get("/nowhere").json == {"error": "not found", "detail": None}
    r = c.get("/teapot")
    assert r.status_code == 418 and r.json == {"detail": "I'm a Teapot"}  # errors are JSON by default
    r = c.get("/missing")
    assert r.status_code == 410 and r.json == {"error": "gone"}
    r = c.get("/custom")
    assert r.status_code == 409 and r.text == "handmade"


def test_unhandled_exception_gives_500(capsys):
    app = Baemax()

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    r = app.test_client().get("/boom")
    assert r.status_code == 500 and "kaboom" not in r.text
    assert "kaboom" in capsys.readouterr().err

    app.debug = True
    app._changed()
    assert "kaboom" in app.test_client().get("/boom").text


def test_testing_mode_reraises(app):
    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    with pytest.raises(RuntimeError):
        app.test_client().get("/boom")


def test_custom_500_handler():
    app = Baemax()

    @app.errorhandler(500)
    def crashed(exc):
        return {"error": type(exc).__name__}, 500

    @app.get("/boom")
    def boom():
        raise KeyError("x")

    assert app.test_client().get("/boom").json == {"error": "KeyError"}


# -- blueprints ----------------------------------------------------------------

def test_blueprints_with_scoped_hooks(app):
    api = Blueprint("api", url_prefix="/api")

    @api.before_request
    def need_key():
        if request.headers.get("X-Key") != "secret":
            abort(401)

    @api.after_request
    def stamp(resp):
        resp.headers["X-Api"] = "1"
        return resp

    @api.get("/items/<int:item_id>")
    def item(item_id):
        return {"item": item_id}

    @app.get("/public")
    def public():
        return "public"

    app.register_blueprint(api)
    c = app.test_client()
    assert c.get("/api/items/3").status_code == 401
    r = c.get("/api/items/3", headers={"X-Key": "secret"})
    assert r.json == {"item": 3} and r.headers["X-Api"] == "1"
    r = c.get("/public")
    assert r.text == "public" and "X-Api" not in r.headers
    assert app.url_for("api.item", item_id=9) == "/api/items/9"


# -- startup and shutdown ------------------------------------------------------

def test_lifespan_and_startup_hooks():
    events = []

    @contextlib.contextmanager
    def lifespan(app):
        events.append("open")
        yield {"db": {"connected": True}}
        events.append("close")

    app = Baemax(lifespan=lifespan)

    @app.on_startup
    def started():
        events.append("startup")

    @app.on_shutdown
    def stopped():
        events.append("shutdown")

    @app.get("/")
    def index():
        return app.state.db

    with app.test_client() as c:
        assert events == ["startup", "open"]
        assert c.get("/").json == {"connected": True}
    assert events == ["startup", "open", "close", "shutdown"]


def test_routes_added_later_are_seen(app):
    c = app.test_client()
    assert c.get("/late").status_code == 404

    @app.get("/late")
    def late():
        return "late"

    assert c.get("/late").text == "late"


def test_wsgi_interface(app):
    @app.post("/w/<name>")
    def w(name):
        return {"name": name, "q": request.args.get("q"), "body": request.get_data(as_text=True)}, 201

    import io

    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    environ = {
        "REQUEST_METHOD": "POST", "PATH_INFO": "/w/asha", "QUERY_STRING": "q=1", "SERVER_NAME": "x",
        "SERVER_PORT": "80", "HTTP_HOST": "x", "CONTENT_LENGTH": "5", "CONTENT_TYPE": "text/plain",
        "wsgi.input": io.BytesIO(b"hello"), "wsgi.url_scheme": "https",
    }
    body = b"".join(app(environ, start_response))
    assert captured["status"] == "201 Created"
    assert captured["headers"]["Content-Type"] == "application/json"
    assert captured["headers"]["Content-Length"] == str(len(body))
    assert body == b'{"name":"asha","q":"1","body":"hello"}'


def test_http_error_is_exported():
    err = HTTPError(404, "nope")
    assert err.code == 404 and str(err) == "404 Not Found: nope"

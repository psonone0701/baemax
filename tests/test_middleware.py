"""The built-in middleware."""

import gzip
import io
import json
import logging
import threading
import time

import pytest

from baemax import Baemax, Response, Server, abort, g, request
from baemax.middleware import (
    CORS, ErrorHandler, GZip, HTTPSRedirect, ProcessTime, ProxyHeaders, RequestID, RequestLogger,
    SecurityHeaders, Sessions, TrustedHost,
)


def make_app():
    app = Baemax()

    @app.get("/")
    def index():
        return "hello"

    @app.get("/big")
    def big():
        return {"items": ["some repeated text"] * 200}

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    @app.get("/missing")
    def missing():
        abort(404, "no such thing")

    return app


def test_errors_are_json_by_default():
    c = make_app().test_client()
    r = c.get("/nope")
    assert r.status_code == 404 and r.json == {"detail": "Not Found"} and r.content_type == "application/json"
    assert c.get("/missing").json == {"detail": "no such thing"}
    r = c.post("/")
    assert r.status_code == 405 and r.json == {"detail": "Method Not Allowed"} and "GET" in r.headers["Allow"]


def test_add_middleware_forms_and_order():
    app = make_app()
    seen = []

    def outer(req, call_next):
        seen.append("outer")
        return call_next(req)

    class Inner:
        def __init__(self, tag):
            self.tag = tag

        def __call__(self, req, call_next):
            seen.append(self.tag)
            return call_next(req)

    app.add_middleware(outer)
    app.add_middleware(Inner, tag="inner")          # a class with its settings
    app.add_middleware(ProcessTime("X-Took"))       # a built-in object
    r = app.test_client().get("/")
    assert seen == ["outer", "inner"] and float(r.headers["X-Took"]) >= 0
    with pytest.raises(TypeError):
        app.add_middleware(outer, tag="x")
    with pytest.raises(TypeError):
        app.add_middleware(42)


# -- RequestLogger ---------------------------------------------------------------

def test_request_logger_text_json_skip_and_ids():
    app = make_app()
    out = io.StringIO()
    app.add_middleware(RequestID())
    app.add_middleware(RequestLogger(stream=out, skip=("/big",)))
    c = app.test_client()
    c.get("/?a=1")
    c.get("/big")
    c.get("/nope")
    c.get("/boom")
    lines = out.getvalue().splitlines()
    assert len(lines) == 3
    assert " 127.0.0.1 GET /?a=1 200 5B " in lines[0] and "ms id=" in lines[0]
    assert " GET /nope 404 " in lines[1] and " GET /boom 500 " in lines[2]

    app = make_app()
    out = io.StringIO()
    app.add_middleware(RequestLogger(stream=out, format="json"))
    app.test_client().get("/?a=1")
    record = json.loads(out.getvalue())
    assert record["method"] == "GET" and record["path"] == "/" and record["query"] == "a=1"
    assert record["status"] == 200 and record["bytes"] == 5 and record["ms"] >= 0


def test_request_logger_slow_only_and_logging_module(caplog):
    app = make_app()

    @app.get("/slow")
    def slow():
        time.sleep(0.03)
        return "ok"

    out = io.StringIO()
    app.add_middleware(RequestLogger(stream=out, slow_ms=20))
    c = app.test_client()
    c.get("/")
    c.get("/slow")
    assert out.getvalue().count("\n") == 1 and "/slow" in out.getvalue()

    app = make_app()
    app.add_middleware(RequestLogger(logger=logging.getLogger("access")))
    with caplog.at_level(logging.INFO, logger="access"):
        app.test_client().get("/")
    assert any("GET / 200" in message for message in caplog.messages)


# -- ErrorHandler ----------------------------------------------------------------

def test_error_handler_reports_and_answers_in_json(caplog):
    app = make_app()
    reported = []
    app.add_middleware(ErrorHandler(on_error=lambda req, exc: reported.append((req.path, str(exc))),
                                    status={PermissionError: 403}))

    @app.get("/forbidden")
    def forbidden():
        raise PermissionError("not yours")

    c = app.test_client()
    with caplog.at_level(logging.ERROR, logger="baemax.error"):
        r = c.get("/boom")
    assert r.status_code == 500 and r.json == {"detail": "Internal Server Error"}
    assert reported == [("/boom", "kaboom")]
    assert any("unhandled error in GET /boom" in message for message in caplog.messages)
    assert caplog.records[-1].exc_info[0] is RuntimeError

    r = c.get("/forbidden")
    assert r.status_code == 403 and r.json == {"detail": "not yours"} and len(reported) == 1
    assert c.get("/nope").json == {"detail": "Not Found"}           # HTTP errors keep their own status
    assert c.get("/missing").json == {"detail": "no such thing"}


def test_error_handler_debug_and_precedence():
    app = make_app()
    app.add_middleware(ErrorHandler(debug=True, logger=logging.getLogger("quiet")))

    @app.errorhandler(RuntimeError)
    def runtime(exc):
        return {"mine": str(exc)}, 418

    @app.errorhandler(404)
    def not_found(exc):
        return {"custom": 404}, 404

    @app.get("/value")
    def value():
        raise ValueError("bad value")

    c = app.test_client()
    assert c.get("/boom").json == {"mine": "kaboom"}                 # the specific handler wins
    assert c.get("/nope").json == {"custom": 404}                    # so does a status handler
    r = c.get("/value")
    assert r.status_code == 500 and r.json["error"] == "ValueError: bad value" and "Traceback" in r.json["traceback"]


def test_error_handler_catches_errors_from_inner_middleware():
    app = make_app()
    app.add_middleware(ErrorHandler(logger=logging.getLogger("quiet")))

    @app.middleware
    def broken(req, call_next):
        raise KeyError("oops")

    r = app.test_client().get("/")
    assert r.status_code == 500 and r.json == {"detail": "Internal Server Error"}


# -- CORS ------------------------------------------------------------------------

def test_cors_simple_requests():
    app = make_app()
    app.add_middleware(CORS, allow_origins=["https://app.example.com"], expose_headers=["X-Total"],
                       allow_credentials=True)
    c = app.test_client()
    assert "Access-Control-Allow-Origin" not in c.get("/").headers          # not a cross-origin request
    r = c.get("/", headers={"Origin": "https://app.example.com"})
    assert r.headers["Access-Control-Allow-Origin"] == "https://app.example.com"
    assert r.headers["Access-Control-Allow-Credentials"] == "true"
    assert r.headers["Access-Control-Expose-Headers"] == "X-Total" and r.headers["Vary"] == "Origin"
    r = c.get("/", headers={"Origin": "https://evil.example.com"})
    assert r.text == "hello" and "Access-Control-Allow-Origin" not in r.headers


def test_cors_preflight_and_wildcards():
    app = make_app()
    app.add_middleware(CORS(allow_origins=["https://app.example.com"], allow_methods=["GET", "POST"],
                            allow_headers=["X-Token"], max_age=60))
    c = app.test_client()
    ask = {"Origin": "https://app.example.com", "Access-Control-Request-Method": "POST",
           "Access-Control-Request-Headers": "X-Token, Content-Type"}
    r = c.options("/", headers=ask)
    assert r.status_code == 200 and r.headers["Access-Control-Allow-Origin"] == "https://app.example.com"
    assert r.headers["Access-Control-Allow-Methods"] == "GET, POST" and r.headers["Access-Control-Max-Age"] == "60"
    assert "X-Token" in r.headers["Access-Control-Allow-Headers"]
    assert c.options("/", headers={**ask, "Origin": "https://evil.example.com"}).status_code == 400
    assert c.options("/", headers={**ask, "Access-Control-Request-Method": "DELETE"}).status_code == 400
    assert c.options("/", headers={**ask, "Access-Control-Request-Headers": "X-Other"}).status_code == 400

    app = make_app()
    app.add_middleware(CORS(allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]))
    c = app.test_client()
    assert c.get("/", headers={"Origin": "https://anything.dev"}).headers["Access-Control-Allow-Origin"] == "*"
    r = c.options("/", headers={"Origin": "https://x.dev", "Access-Control-Request-Method": "PATCH",
                                "Access-Control-Request-Headers": "X-Whatever"})
    assert r.status_code == 200 and r.headers["Access-Control-Allow-Headers"] == "X-Whatever"

    app = make_app()
    app.add_middleware(CORS(allow_origin_regex=r"https://.*\.example\.com"))
    c = app.test_client()
    assert c.get("/", headers={"Origin": "https://a.example.com"}).headers["Access-Control-Allow-Origin"] \
        == "https://a.example.com"
    assert "Access-Control-Allow-Origin" not in c.get("/", headers={"Origin": "https://example.org"}).headers


# -- GZip ------------------------------------------------------------------------

def test_gzip():
    app = make_app()

    @app.get("/stream")
    def stream():
        return Response((f"line {n} of the stream\n" for n in range(200)), mimetype="text/plain")

    @app.get("/image")
    def image():
        return Response(b"\x89PNG" + b"0" * 2000, mimetype="image/png")

    app.add_middleware(GZip(minimum_size=500))
    c = app.test_client()
    plain = c.get("/big")
    assert "Content-Encoding" not in plain.headers
    packed = c.get("/big", headers={"Accept-Encoding": "gzip, deflate"})
    assert packed.headers["Content-Encoding"] == "gzip" and packed.headers["Vary"] == "Accept-Encoding"
    assert len(packed.body) < len(plain.body) / 5 and gzip.decompress(packed.body) == plain.body
    assert "Content-Encoding" not in c.get("/", headers={"Accept-Encoding": "gzip"}).headers      # too small
    assert "Content-Encoding" not in c.get("/image", headers={"Accept-Encoding": "gzip"}).headers  # already compressed
    r = c.get("/stream", headers={"Accept-Encoding": "gzip"})
    assert r.headers["Content-Encoding"] == "gzip"
    assert gzip.decompress(r.body).decode().count("of the stream") == 200


# -- hosts, proxies, https -------------------------------------------------------

def test_trusted_host():
    app = make_app()
    app.add_middleware(TrustedHost(allowed_hosts=["api.example.com", "*.internal.example.com"]))
    c = app.test_client()
    assert c.get("/", headers={"Host": "api.example.com:8000"}).text == "hello"
    assert c.get("/", headers={"Host": "a.internal.example.com"}).text == "hello"
    assert c.get("/", headers={"Host": "evil.com"}).status_code == 400
    assert c.get("/", headers={"Host": "internal.example.com.evil.com"}).status_code == 400


def test_proxy_headers_and_https_redirect():
    app = make_app()

    @app.get("/who")
    def who():
        return {"ip": request.remote_addr, "scheme": request.scheme, "url": request.url}

    app.add_middleware(ProxyHeaders(trusted=["127.0.0.1", "10.0.0.1"]))
    app.add_middleware(HTTPSRedirect())
    c = app.test_client()
    r = c.get("/who?x=1", headers={"Host": "api.example.com"})
    assert r.status_code == 307 and r.headers["Location"] == "https://api.example.com/who?x=1"
    r = c.get("/who", headers={"Host": "api.example.com", "X-Forwarded-Proto": "https",
                               "X-Forwarded-For": "203.0.113.9, 10.0.0.1"})
    assert r.json == {"ip": "203.0.113.9", "scheme": "https", "url": "https://api.example.com/who"}

    untrusting = make_app()

    @untrusting.get("/who")
    def who2():
        return {"ip": request.remote_addr, "scheme": request.scheme}

    untrusting.add_middleware(ProxyHeaders(trusted=["10.9.9.9"]))   # the test client is not that proxy
    r = untrusting.test_client().get("/who", headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "1.2.3.4"})
    assert r.json == {"ip": "127.0.0.1", "scheme": "http"}


# -- small helpers ---------------------------------------------------------------

def test_request_id():
    app = make_app()

    @app.get("/id")
    def show():
        return {"id": request.id, "g": g.request_id}

    app.add_middleware(RequestID())
    c = app.test_client()
    first, second = c.get("/id"), c.get("/id")
    assert first.json["id"] == first.json["g"] == first.headers["X-Request-ID"]
    assert first.json["id"] != second.json["id"] and len(first.json["id"]) == 16
    assert c.get("/id", headers={"X-Request-ID": "abc-123"}).json["id"] == "abc-123"
    assert c.get("/id", headers={"X-Request-ID": "bad id\twith spaces"}).json["id"] != "bad id\twith spaces"
    assert c.get("/id", headers={"X-Request-ID": "x" * 500}).json["id"] != "x" * 500


def test_security_headers_do_not_override():
    app = make_app()

    @app.get("/frame")
    def frame():
        return "x", {"X-Frame-Options": "SAMEORIGIN"}

    app.add_middleware(ProxyHeaders())
    app.add_middleware(SecurityHeaders(hsts=3600, csp="default-src 'self'", extra={"X-Extra": "1"}))
    c = app.test_client()
    h = c.get("/").headers
    assert h["X-Content-Type-Options"] == "nosniff" and h["X-Frame-Options"] == "DENY"
    assert h["Referrer-Policy"] == "no-referrer" and h["Content-Security-Policy"] == "default-src 'self'"
    assert h["X-Extra"] == "1" and "Strict-Transport-Security" not in h           # plain http
    assert c.get("/frame").headers["X-Frame-Options"] == "SAMEORIGIN"
    secure = c.get("/", headers={"X-Forwarded-Proto": "https"}).headers
    assert secure["Strict-Transport-Security"] == "max-age=3600; includeSubDomains"


# -- Sessions --------------------------------------------------------------------

def session_app(**options):
    app = Baemax()

    @app.post("/login/<name>")
    def login(name):
        request.session["user"] = name
        request.session.setdefault("visits", 0)
        return "ok"

    @app.get("/me")
    def me():
        request.session["visits"] = request.session.get("visits", 0) + 1 if "user" in request.session else 0
        return {"user": request.session.get("user"), "visits": request.session.get("visits")}

    @app.get("/peek")
    def peek():
        return {"user": request.session.get("user")}

    @app.post("/logout")
    def logout():
        request.session.clear()
        return "bye"

    app.add_middleware(Sessions("a-secret-key-of-enough-length", **options))
    return app


def test_sessions_round_trip_and_logout():
    c = session_app().test_client()
    assert c.get("/peek").json == {"user": None} and "session" not in c.cookies   # nothing stored: no cookie
    r = c.post("/login/asha")
    cookie = r.headers["Set-Cookie"]
    assert cookie.startswith("session=") and "HttpOnly" in cookie and "SameSite=lax" in cookie and "Max-Age=" in cookie
    assert c.get("/me").json == {"user": "asha", "visits": 1}
    assert c.get("/me").json == {"user": "asha", "visits": 2}
    assert "Set-Cookie" not in c.get("/peek").headers          # reading does not rewrite the cookie
    r = c.post("/logout")
    assert "Max-Age=0" in r.headers["Set-Cookie"] and "session" not in c.cookies
    assert c.get("/peek").json == {"user": None}


def test_sessions_reject_tampering_and_expiry():
    app = session_app()
    c = app.test_client()
    c.post("/login/asha")
    good = c.cookies["session"]
    data, stamp, signature = good.rsplit(".", 2)
    import base64

    forged = base64.urlsafe_b64encode(b'{"user":"admin"}').rstrip(b"=").decode()
    for bad in (f"{forged}.{stamp}.{signature}", good[:-2] + "xx", "garbage", f"{data}.{int(stamp) + 1}.{signature}"):
        c.cookies["session"] = bad
        assert c.get("/peek").json == {"user": None}, bad
    c.cookies["session"] = good
    assert c.get("/peek").json == {"user": "asha"}

    other = session_app().test_client()                  # same key, different app instance: still valid
    other.cookies["session"] = good
    assert other.get("/peek").json == {"user": "asha"}

    short = session_app(max_age=1).test_client()
    short.post("/login/asha")
    assert short.get("/peek").json == {"user": "asha"}
    time.sleep(2.1)
    assert short.get("/peek").json == {"user": None}

    with pytest.raises(ValueError):
        Sessions("short")


# -- everything together, over a real server, from many threads -------------------

def test_middleware_stack_over_a_real_server():
    app = make_app()
    out = io.StringIO()

    @app.post("/count")
    def count():
        request.session["n"] = request.session.get("n", 0) + 1
        return {"n": request.session["n"], "id": request.id}

    app.add_middleware(ProxyHeaders())
    app.add_middleware(RequestID())
    app.add_middleware(RequestLogger(stream=out))
    app.add_middleware(ErrorHandler(logger=logging.getLogger("quiet")))
    app.add_middleware(CORS(allow_origins=["*"]))
    app.add_middleware(GZip(minimum_size=200))
    app.add_middleware(SecurityHeaders())
    app.add_middleware(Sessions("a-secret-key-of-enough-length"))

    import http.client

    srv = Server(app, "127.0.0.1", 0, quiet=True, threads=4)
    srv.start()
    errors, ids = [], set()
    try:
        def client(number):
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
                cookie = None
                for i in range(1, 21):
                    headers = {"Origin": "https://x.dev", "Accept-Encoding": "gzip"}
                    if cookie:
                        headers["Cookie"] = cookie
                    conn.request("POST", "/count", headers=headers)
                    resp = conn.getresponse()
                    data = json.loads(resp.read())
                    assert data["n"] == i, (number, i, data)
                    assert resp.getheader("Access-Control-Allow-Origin") == "*"
                    assert resp.getheader("X-Content-Type-Options") == "nosniff"
                    assert resp.getheader("X-Request-ID") == data["id"]
                    ids.add(data["id"])
                    cookie = resp.getheader("Set-Cookie").split(";")[0]
                conn.request("GET", "/big", headers={"Accept-Encoding": "gzip"})
                resp = conn.getresponse()
                assert resp.getheader("Content-Encoding") == "gzip"
                assert len(json.loads(gzip.decompress(resp.read()))["items"]) == 200
                conn.request("GET", "/boom")
                resp = conn.getresponse()
                assert resp.status == 500 and json.loads(resp.read()) == {"detail": "Internal Server Error"}
                conn.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        threads = [threading.Thread(target=client, args=(n,)) for n in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
    finally:
        srv.stop()
    assert not errors, errors[:3]
    assert len(ids) == 12 * 20                                      # every request got its own id
    lines = out.getvalue().splitlines()
    assert len(lines) == 12 * 22 and all(" id=" in line for line in lines)

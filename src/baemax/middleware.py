"""Built-in middleware.

::

    from baemax.middleware import CORS, GZip, RequestID, RequestLogger

    app.add_middleware(RequestID())
    app.add_middleware(RequestLogger())
    app.add_middleware(CORS(allow_origins=["https://app.example.com"]))
    app.add_middleware(GZip(minimum_size=1000))

The first middleware added is the outermost one: it sees the request first
and the response last. (FastAPI is the other way round.) So add ProxyHeaders
and RequestID first, RequestLogger after them, and the rest after that.

A middleware is any callable ``(request, call_next) -> response``. The ones in
this module are objects that hold the settings and hand every worker thread
its own function through ``for_thread()``. That function only uses values
owned by its thread, so adding middleware does not make the threads compete
with each other.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import time
import traceback
import zlib

from ._response import HTTPError, Response, _json_response, redirect
from ._state import g

__all__ = [
    "CORS", "ErrorHandler", "GZip", "HTTPSRedirect", "Middleware", "ProcessTime", "ProxyHeaders",
    "RequestID", "RequestLogger", "SecurityHeaders", "Sessions", "TrustedHost",
]


def _own(text):
    """A copy of a string that belongs to the calling thread."""
    return None if text is None else str(text).encode("utf-8").decode("utf-8")


class Middleware:
    """Base class: settings live on the instance, the work is done by for_thread()."""

    def for_thread(self):
        """Return the ``(request, call_next) -> response`` function for the calling thread."""
        raise NotImplementedError

    def __call__(self, request, call_next):
        return self.for_thread()(request, call_next)


# -- request log -----------------------------------------------------------------

class RequestLogger(Middleware):
    """Write one line per request.

    ``stream``   where to write (default: standard error)
    ``logger``   a ``logging.Logger`` to use instead of a stream
    ``format``   "text" (default) or "json" (one JSON object per line)
    ``skip``     paths that are not logged, e.g. ("/health",)
    ``slow_ms``  only log requests that took at least this long

    Text lines look like::

        2026-11-30 18:40:01 127.0.0.1 GET /orders/7?limit=20 200 1630B 5.31ms id=4f1c9a0002
    """

    def __init__(self, stream=None, logger=None, format="text", skip=(), slow_ms=None):
        if format not in ("text", "json"):
            raise ValueError("format must be 'text' or 'json'")
        self.stream = stream
        self.logger = logger
        self.format = format
        self.skip = tuple(skip)
        self.slow_ms = slow_ms

    def for_thread(self):
        logger = self.logger
        if logger is not None:
            emit = logger.info
        else:
            stream = self.stream if self.stream is not None else sys.stderr
            write = stream.write

            def emit(line):
                write(line + "\n")

        as_json = self.format == "json"
        skip = frozenset(_own(path) for path in self.skip)
        slow = None if self.slow_ms is None else float(repr(float(self.slow_ms)))
        clock = time.perf_counter
        now = time.time
        stamp = [0, ""]  # the formatted second, redone once per second
        dumps = json.JSONEncoder(separators=(",", ":"), ensure_ascii=False).encode

        def log(req, status, size, started):
            took = (clock() - started) * 1000.0
            if slow is not None and took < slow:
                return
            second = int(now())
            if second != stamp[0]:
                stamp[0] = second
                stamp[1] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(second))
            request_id = getattr(req, "id", None)
            if as_json:
                record = {"time": stamp[1], "client": req.remote_addr, "method": req.method, "path": req.path,
                          "query": req.query_string, "status": status, "bytes": size, "ms": round(took, 3)}
                if request_id is not None:
                    record["id"] = request_id
                emit(dumps(record))
            elif request_id is None:
                emit(f"{stamp[1]} {req.remote_addr} {req.method} {req.target} {status} {size}B {took:.2f}ms")
            else:
                emit(f"{stamp[1]} {req.remote_addr} {req.method} {req.target} {status} {size}B {took:.2f}ms id={request_id}")

        def middleware(req, call_next):
            if skip and req.path in skip:
                return call_next(req)
            started = clock()
            try:
                resp = call_next(req)
            except BaseException:
                log(req, 500, 0, started)
                raise
            log(req, resp.status, len(resp.body), started)
            return resp

        return middleware


# -- errors ----------------------------------------------------------------------

class ErrorHandler(Middleware):
    """Turn exceptions nobody handled into a clean JSON 500, and report them.

    ``debug``     include the traceback in the response (default: ``app.debug``)
    ``logger``    where to log the exception (default: ``logging.getLogger("baemax.error")``)
    ``on_error``  ``callback(request, exception)``, e.g. to send it to an error tracker
    ``status``    map exception classes to a status: ``{PermissionError: 403, KeyError: 404}``.
                  Those are answered with that status and are not logged as errors.

    It covers handlers, hooks and the middleware added after it. Handlers
    registered with ``@app.errorhandler`` for a specific exception still win.
    """

    def __init__(self, debug=None, logger=None, on_error=None, status=None):
        self.debug = debug
        self.logger = logger if logger is not None else logging.getLogger("baemax.error")
        self.on_error = on_error
        self.status = dict(status or {})
        self._app = None

    def install(self, app):
        self._app = app
        app.register_error_handler(Exception, self.handle)

    def handle(self, exc):
        """Build the response for an exception (also the app's fallback error handler)."""
        if isinstance(exc, HTTPError):
            return exc.get_response()
        for cls in type(exc).__mro__:
            code = self.status.get(cls)
            if code is not None:
                return _json_response({"detail": str(exc) or cls.__name__}, code)
        from ._state import _tl

        req = getattr(_tl, "request", None)
        where = f"{req.method} {req.path}" if req is not None else "request"
        self.logger.error("unhandled error in %s", where, exc_info=(type(exc), exc, exc.__traceback__))
        if self.on_error is not None:
            try:
                self.on_error(req, exc)
            except Exception:
                traceback.print_exc()
        debug = self.debug if self.debug is not None else bool(self._app is not None and self._app.debug)
        body = {"detail": "Internal Server Error"}
        if debug:
            body["error"] = f"{type(exc).__name__}: {exc}"
            body["traceback"] = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        return _json_response(body, 500)

    def for_thread(self):
        handle = self.handle
        from ._response import make_response

        def middleware(req, call_next):
            try:
                return call_next(req)
            except Exception as exc:  # raised by a middleware inside this one
                return make_response(handle(exc))

        return middleware


# -- CORS ------------------------------------------------------------------------

class CORS(Middleware):
    """Cross-Origin Resource Sharing headers and preflight answers.

    ``allow_origins``       list of origins, or ["*"] for any
    ``allow_origin_regex``  a regular expression an origin may match instead
    ``allow_methods``       methods allowed in cross-origin requests, or ["*"]
    ``allow_headers``       request headers allowed, or ["*"]
    ``allow_credentials``   allow cookies and Authorization headers
    ``expose_headers``      response headers the browser may read
    ``max_age``             seconds a browser may cache a preflight answer
    """

    def __init__(self, allow_origins=(), allow_methods=("GET",), allow_headers=(), allow_credentials=False,
                 allow_origin_regex=None, expose_headers=(), max_age=600):
        self.allow_origins = tuple(allow_origins)
        self.allow_methods = tuple(m.upper() for m in allow_methods)
        self.allow_headers = tuple(allow_headers)
        self.allow_credentials = bool(allow_credentials)
        self.allow_origin_regex = allow_origin_regex
        self.expose_headers = tuple(expose_headers)
        self.max_age = int(max_age)

    def for_thread(self):
        any_origin = "*" in self.allow_origins
        origins = frozenset(_own(o) for o in self.allow_origins)
        pattern = re.compile(self.allow_origin_regex).fullmatch if self.allow_origin_regex else None
        credentials = self.allow_credentials
        methods = ("DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT") if "*" in self.allow_methods \
            else self.allow_methods
        methods_text = _own(", ".join(methods))
        any_header = "*" in self.allow_headers
        headers_text = _own(", ".join(sorted({"Accept", "Accept-Language", "Content-Language", "Content-Type",
                                               *self.allow_headers} - {"*"})))
        allowed_headers = frozenset(h.lower() for h in headers_text.split(", "))
        expose_text = _own(", ".join(self.expose_headers)) if self.expose_headers else None
        max_age = _own(str(self.max_age))

        def allowed(origin):
            return any_origin or origin in origins or (pattern is not None and pattern(origin) is not None)

        def middleware(req, call_next):
            headers = req._hd
            origin = headers.get("origin")
            if origin is None:
                return call_next(req)
            if req.method == "OPTIONS" and "access-control-request-method" in headers:
                # Preflight: the browser asks before sending the real request.
                problems = []
                if not allowed(origin):
                    problems.append("origin")
                if headers["access-control-request-method"].upper() not in methods:
                    problems.append("method")
                wanted = headers.get("access-control-request-headers")
                if wanted and not any_header:
                    for name in wanted.split(","):
                        if name.strip().lower() not in allowed_headers:
                            problems.append("headers")
                            break
                if problems:
                    resp = Response("Disallowed CORS " + ", ".join(problems), 400, mimetype="text/plain")
                else:
                    resp = Response("OK", 200, mimetype="text/plain")
                out = resp.headers
                if "origin" not in problems:
                    out["Access-Control-Allow-Origin"] = "*" if any_origin and not credentials else origin
                out["Access-Control-Allow-Methods"] = methods_text
                out["Access-Control-Allow-Headers"] = wanted if any_header and wanted else headers_text
                out["Access-Control-Max-Age"] = max_age
                if credentials:
                    out["Access-Control-Allow-Credentials"] = "true"
                out["Vary"] = "Origin"
                return resp
            resp = call_next(req)
            if allowed(origin):
                out = resp.headers
                if any_origin and not credentials:
                    out["Access-Control-Allow-Origin"] = "*"
                else:
                    out["Access-Control-Allow-Origin"] = origin
                    vary = out.get("Vary")
                    out["Vary"] = "Origin" if not vary else vary if "origin" in vary.lower() else vary + ", Origin"
                if credentials:
                    out["Access-Control-Allow-Credentials"] = "true"
                if expose_text is not None:
                    out["Access-Control-Expose-Headers"] = expose_text
            return resp

        return middleware


# -- compression -----------------------------------------------------------------

class GZip(Middleware):
    """Compress responses for clients that accept gzip.

    Bodies under ``minimum_size`` bytes, responses that are already encoded
    and content that is already compressed (images, video, archives) are left
    alone. Streamed responses are compressed piece by piece.
    """

    def __init__(self, minimum_size=500, level=6):
        self.minimum_size = int(minimum_size)
        self.level = int(level)

    def for_thread(self):
        minimum = int(str(self.minimum_size))
        level = int(str(self.level))
        compressor = zlib.compressobj

        def skip_type(content_type):
            if not content_type:
                return False
            kind = content_type.partition(";")[0].strip().lower()
            return kind.startswith(("image/", "video/", "audio/")) and kind != "image/svg+xml" or kind in (
                "application/zip", "application/gzip", "application/x-gzip", "application/zstd",
                "application/x-7z-compressed", "application/pdf", "font/woff", "font/woff2")

        def squeeze(stream):
            packer = compressor(level, zlib.DEFLATED, 31)
            try:
                for chunk in stream:
                    if type(chunk) is str:
                        chunk = chunk.encode("utf-8")
                    if chunk:
                        data = packer.compress(chunk) + packer.flush(zlib.Z_SYNC_FLUSH)
                        if data:
                            yield data
                yield packer.flush()
            finally:
                closer = getattr(stream, "close", None)
                if closer is not None:
                    closer()

        def middleware(req, call_next):
            resp = call_next(req)
            accepts = req._hd.get("accept-encoding")
            if accepts is None or "gzip" not in accepts.lower():
                return resp
            if resp.status < 200 or resp.status in (204, 304) or skip_type(resp.content_type):
                return resp
            headers = resp._headers
            if headers is not None and headers.get("Content-Encoding") is not None:
                return resp
            if resp.stream is not None:
                resp.stream = squeeze(resp.stream)
                del resp.headers["Content-Length"]
            elif len(resp.body) < minimum:
                return resp
            else:
                packer = compressor(level, zlib.DEFLATED, 31)
                resp.body = packer.compress(resp.body) + packer.flush()
            out = resp.headers
            out["Content-Encoding"] = "gzip"
            vary = out.get("Vary")
            out["Vary"] = "Accept-Encoding" if not vary else vary if "accept-encoding" in vary.lower() \
                else vary + ", Accept-Encoding"
            return resp

        return middleware


# -- hosts, proxies, https ---------------------------------------------------------

class TrustedHost(Middleware):
    """Refuse requests whose Host header is not expected (400).

    ``allowed_hosts``: exact names, or ``*.example.com`` for any subdomain, or
    ``*`` for anything.
    """

    def __init__(self, allowed_hosts=("*",)):
        self.allowed_hosts = tuple(h.lower() for h in allowed_hosts)

    def for_thread(self):
        anything = "*" in self.allowed_hosts
        exact = frozenset(_own(h) for h in self.allowed_hosts if not h.startswith("*."))
        suffixes = tuple(_own(h[1:]) for h in self.allowed_hosts if h.startswith("*."))

        def middleware(req, call_next):
            if not anything:
                host = req._hd.get("host", "").lower()
                if host.startswith("["):  # [::1]:8000
                    host = host.partition("]")[0] + "]"
                else:
                    host = host.partition(":")[0]
                if host not in exact and not (suffixes and host.endswith(suffixes)):
                    return Response("Invalid host header", 400, mimetype="text/plain")
            return call_next(req)

        return middleware


class ProxyHeaders(Middleware):
    """Use X-Forwarded-For and X-Forwarded-Proto from a reverse proxy you trust.

    Sets ``request.remote_addr`` to the real client and ``request.scheme`` to
    what the client used. Only requests arriving from an address in
    ``trusted`` are believed (``"*"`` trusts everyone: only behind a proxy
    that overwrites these headers).
    """

    def __init__(self, trusted=("127.0.0.1", "::1")):
        self.trusted = tuple(trusted)

    def for_thread(self):
        everyone = "*" in self.trusted
        trusted = frozenset(_own(t) for t in self.trusted)

        def middleware(req, call_next):
            if everyone or req.remote_addr in trusted:
                headers = req._hd
                proto = headers.get("x-forwarded-proto")
                if proto is not None:
                    proto = proto.partition(",")[0].strip().lower()
                    if proto in ("http", "https"):
                        req.scheme = proto
                chain = headers.get("x-forwarded-for")
                if chain is not None:
                    # The right-most address that is not one of our proxies is the client.
                    for hop in reversed(chain.split(",")):
                        hop = hop.strip()
                        if hop and (everyone or hop not in trusted):
                            req._addr = hop
                            break
            return call_next(req)

        return middleware


class HTTPSRedirect(Middleware):
    """Redirect plain http requests to https (307). Put ProxyHeaders before it."""

    def for_thread(self):
        def middleware(req, call_next):
            if req.scheme != "https":
                return redirect(f"https://{req.host}{req.target}", 307)
            return call_next(req)

        return middleware


# -- small helpers ------------------------------------------------------------------

_ID_OK = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.:")


class RequestID(Middleware):
    """Give every request an id: ``request.id`` and ``g.request_id``, echoed in a header.

    An id sent by the client in ``header`` is kept if it looks sane, otherwise
    one is generated (unique within this process).
    """

    def __init__(self, header="X-Request-ID", trust_client=True):
        self.header = header
        self.trust_client = trust_client

    def for_thread(self):
        name = _own(self.header)
        key = _own(self.header.lower())
        trust = bool(self.trust_client)
        prefix = os.urandom(5).hex()  # per thread, so ids never collide between threads
        counter = [0]
        ok = _ID_OK

        def middleware(req, call_next):
            request_id = req._hd.get(key) if trust else None
            if request_id is None or not 0 < len(request_id) <= 128 or not ok.issuperset(request_id):
                counter[0] += 1
                request_id = f"{prefix}{counter[0]:06x}"
            req.id = request_id
            g.request_id = request_id
            resp = call_next(req)
            resp.headers[name] = request_id
            return resp

        return middleware


class ProcessTime(Middleware):
    """Add a header with the time the app spent on the request, in seconds."""

    def __init__(self, header="X-Process-Time"):
        self.header = header

    def for_thread(self):
        name = _own(self.header)
        clock = time.perf_counter

        def middleware(req, call_next):
            started = clock()
            resp = call_next(req)
            resp.headers[name] = f"{clock() - started:.6f}"
            return resp

        return middleware


class SecurityHeaders(Middleware):
    """Add the usual protective response headers.

    Defaults: ``X-Content-Type-Options: nosniff``, ``X-Frame-Options: DENY``,
    ``Referrer-Policy: no-referrer``. Pass ``hsts=31536000`` to add
    Strict-Transport-Security (only on https), ``csp="default-src 'self'"``
    for a Content-Security-Policy, and ``extra={...}`` for anything else.
    A header the handler already set is left as it is.
    """

    def __init__(self, frame_options="DENY", referrer_policy="no-referrer", nosniff=True, hsts=None,
                 csp=None, extra=None):
        pairs = []
        if nosniff:
            pairs.append(("X-Content-Type-Options", "nosniff"))
        if frame_options:
            pairs.append(("X-Frame-Options", frame_options))
        if referrer_policy:
            pairs.append(("Referrer-Policy", referrer_policy))
        if csp:
            pairs.append(("Content-Security-Policy", csp))
        pairs.extend((extra or {}).items())
        self.pairs = pairs
        self.hsts = hsts

    def for_thread(self):
        pairs = [(_own(name), _own(value)) for name, value in self.pairs]
        hsts = None if self.hsts is None else _own(f"max-age={int(self.hsts)}; includeSubDomains")

        def middleware(req, call_next):
            resp = call_next(req)
            out = resp.headers
            for name, value in pairs:
                if out.get(name) is None:
                    out.add(name, value)
            if hsts is not None and req.scheme == "https" and out.get("Strict-Transport-Security") is None:
                out.add("Strict-Transport-Security", hsts)
            return resp

        return middleware


# -- sessions -----------------------------------------------------------------------

class Session(dict):
    """``request.session``: a dict kept in a signed cookie."""

    modified = False

    def _touch(self):
        self.modified = True

    def __setitem__(self, key, value):
        dict.__setitem__(self, key, value)
        self.modified = True

    def __delitem__(self, key):
        dict.__delitem__(self, key)
        self.modified = True

    def clear(self):
        dict.clear(self)
        self.modified = True

    def pop(self, key, *default):
        self.modified = True
        return dict.pop(self, key, *default)

    def popitem(self):
        self.modified = True
        return dict.popitem(self)

    def setdefault(self, key, default=None):
        if key not in self:
            self.modified = True
        return dict.setdefault(self, key, default)

    def update(self, *args, **kwargs):
        dict.update(self, *args, **kwargs)
        self.modified = True


class Sessions(Middleware):
    """Signed-cookie sessions: ``request.session["user_id"] = 7``.

    The data is stored in the cookie itself, signed with ``secret_key`` so the
    client cannot change it. It is not encrypted: the user can read it, so do
    not put secrets in it. Keep it small (a cookie holds about 4 KB).

    ``max_age``     seconds a session stays valid (default 14 days); None for
                    a cookie that ends with the browser session
    ``https_only``  set the Secure flag
    ``same_site``   "lax" (default), "strict" or "none"
    """

    def __init__(self, secret_key, cookie_name="session", max_age=14 * 24 * 3600, path="/", same_site="lax",
                 https_only=False, domain=None):
        if not secret_key:
            raise ValueError("Sessions needs a secret_key")
        self.secret = secret_key.encode("utf-8") if isinstance(secret_key, str) else bytes(secret_key)
        if len(self.secret) < 16:
            raise ValueError("the session secret_key must be at least 16 bytes long")
        self.cookie_name = cookie_name
        self.max_age = max_age
        self.path = path
        self.same_site = same_site
        self.https_only = https_only
        self.domain = domain

    def for_thread(self):
        secret = bytes(bytearray(self.secret))  # this thread's own copy
        name = _own(self.cookie_name)
        max_age = None if self.max_age is None else int(str(int(self.max_age)))
        attributes = f"; Path={self.path}; HttpOnly; SameSite={self.same_site}"
        if self.https_only:
            attributes += "; Secure"
        if self.domain:
            attributes += f"; Domain={self.domain}"
        if max_age is not None:
            attributes += f"; Max-Age={max_age}"
        attributes = _own(attributes)
        gone = _own(f"{self.cookie_name}=; Path={self.path}; Max-Age=0; HttpOnly; SameSite={self.same_site}")
        encode = json.JSONEncoder(separators=(",", ":")).encode
        decode = json.JSONDecoder().decode
        now = time.time

        def sign(payload):
            return base64.urlsafe_b64encode(hmac.new(secret, payload, hashlib.sha256).digest()).rstrip(b"=")

        def load(cookie):
            try:
                data, stamp, signature = cookie.encode("ascii").rsplit(b".", 2)
                if not hmac.compare_digest(sign(data + b"." + stamp), signature):
                    return None
                if max_age is not None and now() - int(stamp) > max_age:
                    return None
                value = decode(base64.urlsafe_b64decode(data + b"=" * (-len(data) % 4)).decode("utf-8"))
                return value if type(value) is dict else None
            except (ValueError, UnicodeError):
                return None

        def dump(session):
            data = base64.urlsafe_b64encode(encode(session).encode("utf-8")).rstrip(b"=")
            data += b"." + str(int(now())).encode("ascii")
            return (data + b"." + sign(data)).decode("ascii")

        def middleware(req, call_next):
            session = Session()
            cookie = req.cookies.get(name)
            had_cookie = cookie is not None
            if had_cookie:
                stored = load(cookie)
                if stored:
                    dict.update(session, stored)
            req.session = session
            resp = call_next(req)
            if session.modified:
                if session:
                    resp.headers.add("Set-Cookie", f"{name}={dump(session)}{attributes}")
                elif had_cookie:
                    resp.headers.add("Set-Cookie", gone)
            return resp

        return middleware

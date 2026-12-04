"""A test client that calls the app directly, without sockets."""

from urllib.parse import quote, urlencode

from .jsonx import dumps
from ._request import Request

_SAFE = "/:@!$&'()*+,;=-._~%"


class TestClient:
    """Call the app in-process::

        client = app.test_client()
        r = client.post("/items", json={"name": "x"})
        assert r.status_code == 201 and r.json["name"] == "x"

    Used as a context manager it also runs the app's startup and shutdown
    (lifespan) code. Cookies set by responses are sent back on later requests.
    """

    __test__ = False  # not a pytest test class

    def __init__(self, app):
        self.app = app
        self.cookies = {}

    def __enter__(self):
        self.app.startup()
        return self

    def __exit__(self, *exc_info):
        self.app.shutdown()

    def open(self, method, path, *, query=None, headers=None, data=None, json=None, cookies=None):
        lowered = {}
        if headers:
            for name, value in headers.items() if hasattr(headers, "items") else headers:
                lowered[str(name).lower()] = str(value)
        body = b""
        if json is not None:
            body = dumps(json).encode("utf-8")
            lowered.setdefault("content-type", "application/json")
        elif isinstance(data, dict):
            body = urlencode(data, doseq=True).encode("utf-8")
            lowered.setdefault("content-type", "application/x-www-form-urlencoded")
        elif isinstance(data, str):
            body = data.encode("utf-8")
        elif data is not None:
            body = bytes(data)
        if body or method in ("POST", "PUT", "PATCH"):
            lowered["content-length"] = str(len(body))
        jar = dict(self.cookies)
        if cookies:
            jar.update(cookies)
        if jar and "cookie" not in lowered:
            lowered["cookie"] = "; ".join(f"{name}={quote(str(value), safe='')}" for name, value in jar.items())
        lowered.setdefault("host", "testserver")

        target = quote(path, safe=_SAFE + "?=&")
        if query:
            target += ("&" if "?" in target else "?") + urlencode(query, doseq=True)
        request = Request(method.upper(), target, lowered, body, ("127.0.0.1", 0))
        response = self.app.dispatch(request)

        if response.stream is not None:
            stream, response.stream = response.stream, None
            pieces = [piece.encode("utf-8") if isinstance(piece, str) else piece for piece in stream]
            closer = getattr(stream, "close", None)
            if closer is not None:
                closer()
            response.body = b"".join(pieces)
        if method.upper() == "HEAD":
            response.body = b""
        if response._headers is not None:
            for value in response._headers.getlist("Set-Cookie"):
                self._store_cookie(value)
        return response

    def _store_cookie(self, header):
        first, _, attributes = header.partition(";")
        name, _, value = first.partition("=")
        name = name.strip()
        if "max-age=0" in attributes.lower().replace(" ", ""):
            self.cookies.pop(name, None)
        else:
            from .http import unquote

            self.cookies[name] = unquote(value.strip())

    def get(self, path, **options):
        return self.open("GET", path, **options)

    def head(self, path, **options):
        return self.open("HEAD", path, **options)

    def options(self, path, **options):
        return self.open("OPTIONS", path, **options)

    def post(self, path, **options):
        return self.open("POST", path, **options)

    def put(self, path, **options):
        return self.open("PUT", path, **options)

    def patch(self, path, **options):
        return self.open("PATCH", path, **options)

    def delete(self, path, **options):
        return self.open("DELETE", path, **options)

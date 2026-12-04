"""Response objects and the helpers that build them."""

import dataclasses
from urllib.parse import quote

from .http import http_date, phrase
from .jsonx import dumps, loads


class HTTPError(Exception):
    """Raise (or call ``abort``) to stop a handler with an HTTP error."""

    def __init__(self, status=500, description=None, headers=None, response=None):
        Exception.__init__(self, status, description)
        self.status = int(status)
        self.description = description
        self.headers = headers
        self.response = response

    @property
    def code(self):
        return self.status

    def get_response(self):
        """The response sent when no error handler is registered for this error."""
        if self.response is not None:
            return self.response
        return error_response(self.status, self.description, self.headers)

    def __str__(self):
        text = f"{self.status} {phrase(self.status)}"
        return f"{text}: {self.description}" if self.description else text


def abort(status, description=None, headers=None):
    """Stop the current handler: ``abort(404)`` or ``abort(400, "bad id")``."""
    if isinstance(status, Response):
        raise HTTPError(status.status, response=status)
    raise HTTPError(status, description, headers)


def _check_header(name, value):
    name = str(name)
    value = str(value)
    if not name or ":" in name or " " in name or "\r" in name or "\n" in name:
        raise ValueError(f"invalid header name: {name!r}")
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError(f"header {name!r} contains a line break")
    return name, value


class ResponseHeaders:
    """Response headers: ``h["X-Id"] = "1"`` replaces, ``h.add(...)`` appends.

    It holds no reference back to its Response. A Response and its headers
    pointing at each other would be a reference cycle, which only the garbage
    collector can free, and on free-threaded Python a collection pauses every
    thread. Nothing on the request path creates a cycle.
    """

    __slots__ = ("_items",)

    def __init__(self):
        self._items = []

    def add(self, name, value):
        self._items.append(_check_header(name, value))

    def __setitem__(self, name, value):
        name, value = _check_header(name, value)
        low = name.lower()
        items = self._items
        if items:
            self._items = items = [item for item in items if item[0].lower() != low]
        items.append((name, value))

    def __delitem__(self, name):
        low = name.lower()
        self._items = [item for item in self._items if item[0].lower() != low]

    def get(self, name, default=None):
        low = name.lower()
        for key, value in self._items:
            if key.lower() == low:
                return value
        return default

    def getlist(self, name):
        low = name.lower()
        return [value for key, value in self._items if key.lower() == low]

    def __getitem__(self, name):
        value = self.get(name)
        if value is None:
            raise KeyError(name)
        return value

    def __contains__(self, name):
        return self.get(name) is not None

    def pop(self, name, default=None):
        value = self.get(name, default)
        del self[name]
        return value

    def setdefault(self, name, value):
        current = self.get(name)
        if current is None:
            self[name] = value
            return value
        return current

    def update(self, other):
        for name, value in other.items() if hasattr(other, "items") else other:
            self[name] = value

    def items(self):
        return list(self._items)

    def __iter__(self):
        return iter(list(self._items))

    def __len__(self):
        return len(self._items)

    def __repr__(self):
        return f"ResponseHeaders({self._items!r})"


class Response:
    """An HTTP response.

    ``body`` may be str, bytes, or any iterable of str/bytes. An iterable is
    streamed to the client piece by piece (chunked transfer encoding), which
    is how you send large downloads or server-sent events.
    """

    _headers = None
    stream = None

    def __init__(self, body=b"", status=200, headers=None, content_type=None, mimetype=None):
        kind = type(body)
        if kind is bytes:
            self.body = body
        elif kind is str:
            self.body = body.encode("utf-8")
        elif body is None:
            self.body = b""
        elif kind is bytearray or kind is memoryview:
            self.body = bytes(body)
        elif hasattr(body, "__iter__"):
            self.body = b""
            self.stream = body
        else:
            raise TypeError(f"response body must be str, bytes or an iterable, not {kind.__name__}")
        self.status = status
        if content_type is None:
            if mimetype is None:
                content_type = "text/html; charset=utf-8"
            elif mimetype.startswith("text/") and "charset" not in mimetype:
                content_type = mimetype + "; charset=utf-8"
            else:
                content_type = mimetype
        # While there is no headers object the content type lives in _ct;
        # once headers exist it is an ordinary "Content-Type" header.
        self._ct = content_type
        if headers:
            target = self.headers
            for name, value in headers.items() if hasattr(headers, "items") else headers:
                if str(name).lower() == "content-type":
                    target[name] = value
                else:
                    target.add(name, value)

    @property
    def headers(self) -> ResponseHeaders:
        found = self._headers
        if found is None:
            found = self._headers = ResponseHeaders()
            if self._ct is not None:
                found._items.append(("Content-Type", self._ct))
        return found

    @property
    def content_type(self):
        found = self._headers
        return self._ct if found is None else found.get("Content-Type")

    @content_type.setter
    def content_type(self, value):
        if self._headers is None:
            self._ct = value
        elif value is None:
            del self._headers["Content-Type"]
        else:
            self._headers["Content-Type"] = value

    @property
    def status_code(self):
        return self.status

    @status_code.setter
    def status_code(self, value):
        self.status = int(value)

    @property
    def data(self):
        return self.body

    @data.setter
    def data(self, value):
        self.body = value.encode("utf-8") if isinstance(value, str) else bytes(value)

    @property
    def mimetype(self):
        value = self.content_type or ""
        return value.partition(";")[0].strip().lower()

    @property
    def is_json(self):
        mimetype = self.mimetype
        return mimetype == "application/json" or mimetype.endswith("+json")

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

    @property
    def json(self):
        return loads(self.body)

    def get_json(self):
        return loads(self.body)

    def get_data(self, as_text=False):
        return self.text if as_text else self.body

    def set_cookie(self, key, value="", max_age=None, expires=None, path="/", domain=None,
                   secure=False, httponly=False, samesite=None):
        parts = [f"{key}={quote(str(value), safe='')}"]
        if domain:
            parts.append(f"Domain={domain}")
        if max_age is not None:
            parts.append(f"Max-Age={int(max_age)}")
        if expires is not None:
            if hasattr(expires, "timestamp"):
                expires = expires.timestamp()
            parts.append(f"Expires={http_date(expires) if isinstance(expires, (int, float)) else expires}")
        if path:
            parts.append(f"Path={path}")
        if secure:
            parts.append("Secure")
        if httponly:
            parts.append("HttpOnly")
        if samesite:
            parts.append(f"SameSite={samesite}")
        self.headers.add("Set-Cookie", "; ".join(parts))

    def delete_cookie(self, key, path="/", domain=None):
        self.set_cookie(key, "", max_age=0, expires=0, path=path, domain=domain)

    def __repr__(self):
        return f"<Response {self.status} {len(self.body)} bytes>"


def _json_response(obj, status=200):
    resp = Response.__new__(Response)
    resp.body = dumps(obj).encode("utf-8")
    resp.status = status
    resp._ct = "application/json"
    return resp


def jsonify(*args, **kwargs):
    """Build a JSON response: ``jsonify(id=1)``, ``jsonify([1, 2])``."""
    if args and kwargs:
        raise TypeError("jsonify takes positional or keyword arguments, not both")
    if kwargs:
        return _json_response(kwargs)
    if len(args) == 1:
        return _json_response(args[0])
    return _json_response(list(args))


def redirect(location, code=302):
    resp = Response(f'Redirecting to <a href="{location}">{location}</a>.\n', code)
    resp.headers["Location"] = location
    return resp


def error_response(status, description=None, headers=None):
    """The response used when no error handler is registered: ``{"detail": "Not Found"}``."""
    resp = _json_response({"detail": description or phrase(status)}, status)
    if headers:
        target = resp.headers
        for name, value in headers.items() if hasattr(headers, "items") else headers:
            target[name] = value
    return resp


def make_response(rv):
    """Turn a handler's return value into a Response.

    Accepted: Response, str, bytes, dict or list (sent as JSON), an iterable
    (streamed), and the tuples ``(body, status)``, ``(body, headers)`` and
    ``(body, status, headers)``.
    """
    kind = type(rv)
    if kind is Response:
        return rv
    if kind is str or kind is bytes:
        return Response(rv)
    if kind is dict or kind is list:
        return _json_response(rv)
    if kind is tuple:
        size = len(rv)
        status = headers = None
        if size == 2:
            body, second = rv
            if isinstance(second, int):
                status = second
            else:
                headers = second
        elif size == 3:
            body, status, headers = rv
        else:
            raise TypeError("a handler may return (body, status), (body, headers) or (body, status, headers)")
        resp = make_response(body)
        if status is not None:
            resp.status = int(status)
        if headers:
            target = resp.headers
            for name, value in headers.items() if hasattr(headers, "items") else headers:
                target[name] = value
        return resp
    if rv is None:
        raise TypeError(
            "the handler returned None; return a str, bytes, dict, list, tuple, iterable or Response"
        )
    if isinstance(rv, Response):
        return rv
    if isinstance(rv, (dict, list)):
        return _json_response(rv)
    dump = getattr(rv, "model_dump_json", None)  # a Pydantic model
    if dump is not None:
        resp = Response.__new__(Response)
        resp.body = dump().encode("utf-8")
        resp.status = 200
        resp._ct = "application/json"
        return resp
    if dataclasses.is_dataclass(rv):
        return _json_response(rv)
    if isinstance(rv, (str, bytes, bytearray)) or hasattr(rv, "__iter__"):
        return Response(rv)
    raise TypeError(f"a handler returned {kind.__name__}, which cannot be turned into a response")


__all__ = [
    "HTTPError", "Response", "ResponseHeaders", "abort", "error_response",
    "jsonify", "make_response", "redirect",
]

"""The Request object. Everything beyond method and path is parsed on first use."""

import io
import re

from .http import Headers, MultiDict, parse_cookies, parse_query, unquote
from .jsonx import loads
from ._response import HTTPError


class _Unset:
    """Marker for 'not computed yet' (a class, so loading it never contends)."""


_OPTION_RE = re.compile(r';\s*([\w!#$%&\'*+.^`|~-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;]*))')


def parse_options(value: str):
    """Split ``text/html; charset=utf-8`` into ``("text/html", {"charset": "utf-8"})``."""
    main, sep, rest = value.partition(";")
    options = {}
    if sep:
        for match in _OPTION_RE.finditer(";" + rest):
            quoted = match.group(2)
            if quoted is not None:
                options[match.group(1).lower()] = re.sub(r"\\(.)", r"\1", quoted)
            else:
                options[match.group(1).lower()] = match.group(3).strip()
    return main.strip().lower(), options


class FileStorage:
    """One uploaded file from a multipart form."""

    __slots__ = ("name", "filename", "content_type", "data")

    def __init__(self, name, filename, content_type, data):
        self.name = name
        self.filename = filename
        self.content_type = content_type
        self.data = data

    def read(self) -> bytes:
        return self.data

    @property
    def stream(self):
        return io.BytesIO(self.data)

    def save(self, destination):
        with open(destination, "wb") as handle:
            handle.write(self.data)

    def __len__(self):
        return len(self.data)

    def __repr__(self):
        return f"<FileStorage {self.filename!r} ({len(self.data)} bytes)>"


def parse_multipart(body: bytes, boundary: str):
    """Parse a multipart/form-data body into (field pairs, file pairs)."""
    fields, files = [], []
    delimiter = b"--" + boundary.encode("latin-1")
    start = body.find(delimiter)
    if start < 0:
        return fields, files
    for section in body[start + len(delimiter):].split(b"\r\n" + delimiter):
        if section[:2] == b"--":  # closing delimiter
            break
        line_end = section.find(b"\r\n")
        if line_end < 0:
            continue
        section = section[line_end + 2:]
        if section[:2] == b"\r\n":
            head, content = b"", section[2:]
        else:
            head, sep, content = section.partition(b"\r\n\r\n")
            if not sep:
                continue
        disposition = content_type = None
        for line in head.decode("utf-8", "replace").split("\r\n"):
            name, _, value = line.partition(":")
            name = name.strip().lower()
            if name == "content-disposition":
                disposition = value.strip()
            elif name == "content-type":
                content_type = value.strip()
        if disposition is None:
            continue
        _, options = parse_options(disposition)
        field = options.get("name")
        if field is None:
            continue
        filename = options.get("filename")
        if filename is not None:
            files.append((field, FileStorage(field, filename, content_type, content)))
        else:
            fields.append((field, content.decode("utf-8", "replace")))
    return fields, files


class Request:
    """An incoming HTTP request.

    Handlers normally reach it through the ``baemax.request`` proxy. You can
    set your own attributes on it (``request.user = ...``).
    """

    query_string = ""
    scheme = "http"
    endpoint = None
    _view_args = None
    _error = None
    _headers = None
    _args = None
    _form = None
    _files = None
    _cookies = None
    _json = _Unset

    def __init__(self, method, target, headers=None, body=b"", addr=None):
        self.method = method
        self.target = target
        self._hd = {} if headers is None else headers  # names already lowercased
        self.body = body
        self._addr = addr
        mark = target.find("?")
        if mark < 0:
            path = target
        else:
            path = target[:mark]
            self.query_string = target[mark + 1:]
        if path[:1] != "/":
            path = self._path_from_absolute(path)
        if "%" in path or not path.isascii():
            path = unquote(path)
        self.path = path

    @staticmethod
    def _path_from_absolute(path):
        # "GET http://host/path" (proxy form) or "OPTIONS *"
        for prefix in ("http://", "https://"):
            if path.startswith(prefix):
                slash = path.find("/", len(prefix))
                return path[slash:] if slash >= 0 else "/"
        return path or "/"

    # -- headers and metadata -------------------------------------------------

    @property
    def headers(self) -> Headers:
        found = self._headers
        if found is None:
            found = self._headers = Headers(self._hd)
        return found

    @property
    def view_args(self) -> dict:
        found = self._view_args
        if found is None:
            found = self._view_args = {}
        return found

    @property
    def host(self):
        return self._hd.get("host", "")

    @property
    def full_path(self):
        return f"{self.path}?{self.query_string}" if self.query_string else self.path

    @property
    def base_url(self):
        return f"{self.scheme}://{self.host}{self.path}"

    @property
    def url(self):
        return f"{self.scheme}://{self.host}{self.full_path}"

    @property
    def remote_addr(self):
        addr = self._addr
        if type(addr) is tuple:
            return addr[0]
        return addr

    @property
    def user_agent(self):
        return self._hd.get("user-agent", "")

    @property
    def content_type(self):
        return self._hd.get("content-type")

    @property
    def mimetype(self):
        return self._hd.get("content-type", "").partition(";")[0].strip().lower()

    @property
    def content_length(self):
        value = self._hd.get("content-length")
        return int(value) if value is not None and value.isdigit() else None

    @property
    def is_json(self):
        mimetype = self.mimetype
        return mimetype == "application/json" or mimetype.endswith("+json")

    @property
    def cookies(self) -> dict:
        found = self._cookies
        if found is None:
            header = self._hd.get("cookie")
            found = self._cookies = parse_cookies(header) if header else {}
        return found

    # -- query string and body ------------------------------------------------

    @property
    def args(self) -> MultiDict:
        """Query string parameters."""
        found = self._args
        if found is None:
            query = self.query_string
            found = self._args = MultiDict(parse_query(query)) if query else MultiDict()
        return found

    @property
    def data(self) -> bytes:
        return self.body

    def get_data(self, as_text=False):
        return self.body.decode("utf-8", "replace") if as_text else self.body

    def _load_form(self):
        mimetype = self.mimetype
        if mimetype == "application/x-www-form-urlencoded":
            self._form = MultiDict(parse_query(self.body.decode("utf-8", "replace")))
            self._files = MultiDict()
        elif mimetype == "multipart/form-data":
            _, options = parse_options(self._hd.get("content-type", ""))
            boundary = options.get("boundary")
            if not boundary:
                raise HTTPError(400, "multipart form without a boundary")
            fields, files = parse_multipart(self.body, boundary)
            self._form = MultiDict(fields)
            self._files = MultiDict(files)
        else:
            self._form = MultiDict()
            self._files = MultiDict()

    @property
    def form(self) -> MultiDict:
        """Form fields from a urlencoded or multipart body."""
        if self._form is None:
            self._load_form()
        return self._form

    @property
    def files(self) -> MultiDict:
        """Uploaded files from a multipart body, as FileStorage objects."""
        if self._files is None:
            self._load_form()
        return self._files

    def get_json(self, force=False, silent=False):
        """Parse the body as JSON.

        Raises 415 when the Content-Type is not JSON (unless ``force``) and 400
        when the body is not valid JSON; with ``silent`` it returns None instead.
        """
        cached = self._json
        if cached is not _Unset:
            return cached
        if not force and not self.is_json:
            if silent:
                return None
            raise HTTPError(415, "the request Content-Type is not application/json")
        try:
            value = loads(self.body)
        except ValueError as exc:
            if silent:
                return None
            raise HTTPError(400, f"the request body is not valid JSON ({exc})") from None
        self._json = value
        return value

    @property
    def json(self):
        return self.get_json()

    def __repr__(self):
        return f"<Request {self.method} {self.target}>"

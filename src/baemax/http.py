"""Small HTTP helpers written so that they touch no shared mutable objects."""

import threading
import time
from http import HTTPStatus

_HEX = "0123456789abcdefABCDEF"


def unquote(text: str) -> str:
    """Percent-decode ``text`` (a str holding latin-1 code points) as UTF-8."""
    if "%" not in text:
        if text.isascii():
            return text
        return text.encode("latin-1", "replace").decode("utf-8", "replace")
    parts = text.split("%")
    out = [parts[0].encode("latin-1", "replace")]
    for part in parts[1:]:
        if len(part) >= 2 and part[0] in _HEX and part[1] in _HEX:
            out.append(bytes.fromhex(part[:2]))
            out.append(part[2:].encode("latin-1", "replace"))
        else:
            out.append(b"%")
            out.append(part.encode("latin-1", "replace"))
    return b"".join(out).decode("utf-8", "replace")


def parse_query(query: str) -> list:
    """Parse ``a=1&b=2`` into a list of (key, value) pairs."""
    pairs = []
    for item in query.split("&"):
        if not item:
            continue
        key, _, value = item.partition("=")
        if "+" in key:
            key = key.replace("+", " ")
        if "+" in value:
            value = value.replace("+", " ")
        if "%" in key or not key.isascii():
            key = unquote(key)
        if "%" in value or not value.isascii():
            value = unquote(value)
        pairs.append((key, value))
    return pairs


def parse_cookies(header: str) -> dict:
    cookies = {}
    for part in header.split(";"):
        name, sep, value = part.partition("=")
        if not sep:
            continue
        name = name.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        if name and name not in cookies:
            cookies[name] = unquote(value) if "%" in value else value
    return cookies


_phrases = threading.local()


def phrase(status: int) -> str:
    """Reason phrase of a status code ("Not Found").

    Looked up once per thread and kept in a thread-owned dict as a thread-owned
    string: the HTTPStatus enum members are objects shared by all threads.
    """
    try:
        cache = _phrases.cache
    except AttributeError:
        cache = _phrases.cache = {}
    found = cache.get(status)
    if found is None:
        try:
            text = HTTPStatus(status).phrase
        except ValueError:
            text = "Unknown"
        found = cache[int(status)] = text.encode("ascii").decode("ascii")  # a new str object
    return found


def http_date(timestamp=None) -> str:
    """Format a timestamp as an HTTP date, e.g. ``Mon, 30 Nov 2026 10:00:00 GMT``."""
    year, month, day, hour, minute, second, weekday = time.gmtime(timestamp)[:7]
    return "%s, %02d %s %04d %02d:%02d:%02d GMT" % (
        ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[weekday],
        day,
        ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[month - 1],
        year,
        hour,
        minute,
        second,
    )


class MultiDict(dict):
    """A dict for query and form data where a key may repeat.

    ``d["k"]`` and ``d.get("k")`` give the first value, ``d.getlist("k")``
    gives all of them.
    """

    __slots__ = ("_extra",)

    def __init__(self, pairs=()):
        # No super().__init__(): the dict starts empty anyway, and super()
        # is one of the calls that does not scale across threads.
        extra = None
        for key, value in pairs:
            if key in self:
                if extra is None:
                    extra = {}
                if key in extra:
                    extra[key].append(value)
                else:
                    extra[key] = [dict.__getitem__(self, key), value]
            else:
                self[key] = value
        self._extra = extra

    def get(self, key, default=None, type=None):
        if key not in self:
            return default
        value = dict.__getitem__(self, key)
        if type is not None:
            try:
                return type(value)
            except (ValueError, TypeError):
                return default
        return value

    def getlist(self, key, type=None) -> list:
        if key not in self:
            return []
        extra = self._extra
        values = extra[key] if extra is not None and key in extra else [dict.__getitem__(self, key)]
        if type is None:
            return list(values)
        out = []
        for value in values:
            try:
                out.append(type(value))
            except (ValueError, TypeError):
                pass
        return out

    def to_dict(self, flat=True) -> dict:
        if flat:
            return dict(self)
        return {key: self.getlist(key) for key in self}


class Headers:
    """Request headers. Lookups ignore case: ``headers["Content-Type"]``."""

    __slots__ = ("_d",)

    def __init__(self, lower_dict=None):
        self._d = {} if lower_dict is None else lower_dict

    @classmethod
    def from_any(cls, source) -> "Headers":
        """Build from a dict or pairs with names in any case."""
        d = {}
        if source:
            items = source.items() if hasattr(source, "items") else source
            for name, value in items:
                d[str(name).lower()] = str(value)
        return cls(d)

    def get(self, name, default=None, type=None):
        value = self._d.get(name.lower())
        if value is None:
            return default
        if type is not None:
            try:
                return type(value)
            except (ValueError, TypeError):
                return default
        return value

    def __getitem__(self, name):
        return self._d[name.lower()]

    def __contains__(self, name):
        return name.lower() in self._d

    def __iter__(self):
        return iter(self._d)

    def __len__(self):
        return len(self._d)

    def keys(self):
        return self._d.keys()

    def values(self):
        return self._d.values()

    def items(self):
        return self._d.items()

    def __repr__(self):
        return f"Headers({self._d!r})"

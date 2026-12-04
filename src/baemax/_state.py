"""Per-thread state, the ``request`` proxy and the ``g`` namespace.

Flask finds the current request through a context variable that is set for
every request. On free-threaded Python that pattern does not scale: the
context variable and the proxy are single objects that every thread touches on
every request (measured: 4 threads ran slower than 1).

baemax keeps the current request in a plain ``threading.local`` and reaches it
through a proxy whose attributes are real properties. That path scales
linearly (3.9x on 4 cores in the same test).
"""

import threading

from ._ft import shared

# Framework state of the current thread: request, app, dispatchers, dumps, loads.
_tl = threading.local()

#: Per-request scratch space, like ``flask.g``: ``g.user = ...``. It is reset
#: at the start of every request and also offers ``g.get(name, default)``,
#: ``g.pop(name, default)`` and ``g.setdefault(name, default)``.
g = threading.local()

_PROPERTIES = (
    "method", "path", "target", "query_string", "full_path", "url", "base_url",
    "host", "scheme", "headers", "cookies", "args", "form", "files", "json",
    "body", "data", "content_type", "content_length", "mimetype", "is_json",
    "remote_addr", "user_agent", "view_args", "endpoint",
)
_METHODS = ("get_json", "get_data")


def _outside():
    raise RuntimeError(
        "No request is active in this thread. `request` and `g` only work inside a "
        "request handler (or a function started with baemax.spawn / baemax.gather)."
    )


def current_request():
    """The real Request object of this thread (not the proxy)."""
    try:
        return _tl.request
    except AttributeError:
        _outside()


def _build_proxy():
    # Generated as top-level code so the property functions are ordinary
    # module-level functions, which the interpreter can call from many threads
    # without contention.
    lines = ["class RequestProxy:", "    __slots__ = ()"]
    for name in _PROPERTIES:
        lines += [
            "    @property",
            f"    def {name}(self):",
            "        try:",
            "            r = _tl.request",
            "        except AttributeError:",
            "            _outside()",
            f"        return r.{name}",
        ]
    for name in _METHODS:
        lines += [
            f"    def {name}(self, *args, **kwargs):",
            f"        return current_request().{name}(*args, **kwargs)",
        ]
    lines += [
        "    def __getattr__(self, name):",
        "        return getattr(current_request(), name)",
        "    def __setattr__(self, name, value):",
        "        setattr(current_request(), name, value)",
        "    def __repr__(self):",
        "        r = getattr(_tl, 'request', None)",
        "        return '<request proxy: no active request>' if r is None else repr(r)",
    ]
    namespace = {"_tl": _tl, "_outside": _outside, "current_request": current_request}
    exec("\n".join(lines), namespace)
    return namespace["RequestProxy"]


RequestProxy = _build_proxy()

#: The current request, usable from any handler: ``request.args``, ``request.json``.
request = shared(RequestProxy())

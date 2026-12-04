"""URL rules and the per-thread router.

Rules use Flask syntax: ``/users/<int:user_id>/files/<path:name>``.

Fixed paths are matched with one dict lookup. Paths with parameters are
matched by walking a tree of path segments. No regular expressions are used:
compiled patterns are shared objects, and calling one from many threads is one
of the things that does not scale on free-threaded Python.

Each worker thread has its own copy of the lookup tables, so matching touches
only objects owned by that thread. The copy is made from a template: the whole
route table described with plain dicts and lists and a number per route, kept
as marshal bytes. Loading those bytes gives a thread its tables in a few
microseconds, whatever the number of routes. The handler behind a number is
copied for the thread only when the thread first serves that route.
"""

import marshal
import sys
import uuid
from urllib.parse import quote, urlencode


class NoMatch:
    """Returned by a converter when a path segment does not fit."""


def convert_int(segment):
    return int(segment) if segment.isascii() and segment.isdigit() else NoMatch


def convert_float(segment):
    whole, dot, fraction = segment.partition(".")
    if dot and segment.isascii() and whole.isdigit() and fraction.isdigit():
        return float(segment)
    return NoMatch


def convert_uuid(segment):
    if len(segment) != 36:
        return NoMatch
    try:
        return uuid.UUID(segment)
    except ValueError:
        return NoMatch


#: name -> converter. None means "any non-empty segment, kept as str".
#: A converter is a function ``segment -> value`` that returns NoMatch to reject.
DEFAULT_CONVERTERS = {
    "string": None,
    "str": None,
    "int": convert_int,
    "float": convert_float,
    "uuid": convert_uuid,
    "path": "path",
}


class Rule:
    """One registered route."""

    __slots__ = ("pattern", "parts", "methods", "endpoint", "func", "blueprint", "is_static", "options")

    def __init__(self, pattern, parts, methods, endpoint, func, blueprint=None):
        self.pattern = pattern
        self.parts = parts
        self.methods = methods
        self.endpoint = endpoint
        self.func = func
        self.blueprint = blueprint
        self.is_static = all(type(part) is str for part in parts)
        self.options = {}

    def __repr__(self):
        return f"<Rule {self.pattern!r} {sorted(self.methods)} -> {self.endpoint}>"


def parse_rule(pattern: str, converters: dict) -> list:
    """Split a rule into parts: a str for fixed text, (converter, name) for a parameter."""
    if not pattern.startswith("/"):
        raise ValueError(f"a URL rule must start with '/': {pattern!r}")
    segments = pattern.split("/")[1:]
    parts = []
    for index, segment in enumerate(segments):
        if "<" not in segment and ">" not in segment:
            parts.append(segment)
            continue
        if not (segment[0] == "<" and segment[-1] == ">" and segment.count("<") == 1 and segment.count(">") == 1):
            raise ValueError(
                f"in {pattern!r}: a parameter must fill a whole path segment, like /<name>/ (got {segment!r})"
            )
        converter, sep, name = segment[1:-1].partition(":")
        if not sep:
            converter, name = "string", converter
        converter = sys.intern(converter)
        if converter not in converters:
            raise ValueError(f"in {pattern!r}: unknown converter {converter!r}")
        if not name.isidentifier():
            raise ValueError(f"in {pattern!r}: {name!r} is not a valid parameter name")
        if converters[converter] == "path" and index != len(segments) - 1:
            raise ValueError(f"in {pattern!r}: a <path:...> parameter must be the last segment")
        # Interned strings are immortal on free-threaded builds: no refcounting.
        parts.append((converter, sys.intern(name)))
    return parts


def build_url(rule: Rule, values: dict) -> str:
    """Fill a rule's parameters; leftover values become the query string."""
    values = dict(values)
    out = []
    for part in rule.parts:
        if type(part) is str:
            out.append(part)
            continue
        converter, name = part
        if name not in values:
            raise ValueError(f"url_for({rule.endpoint!r}) needs a value for {name!r}")
        value = str(values.pop(name))
        out.append(quote(value, safe="/" if converter == "path" else ""))
    url = "/" + "/".join(out)
    if values:
        url += "?" + urlencode(values, doseq=True)
    return url


# A tree node is a plain list so that marshal can copy it:
#   [static, params, catchall, methods]
#   static    fixed segment -> node
#   params    list of (converter name or None, parameter name, node)
#   catchall  (parameter name, methods) for <path:name>, or None
#   methods   HTTP method -> route number (later: the thread's entry for it)
STATIC, PARAMS, CATCHALL, METHODS = 0, 1, 2, 3


def _node():
    return [{}, [], None, None]


def build_template(rules, converters) -> bytes:
    """Describe every route with plain containers and route numbers.

    Returns marshal bytes of ``(static, root)``: ``static`` maps a fixed path
    to its methods dict and ``root`` is the segment tree for rules with
    parameters (None if there are none). A methods dict maps an HTTP method to
    the index of the rule in ``rules``.
    """
    static = {}
    root = None
    all_methods = []
    for number, rule in enumerate(rules):
        if rule.is_static:
            methods = static.get(rule.pattern)
            if methods is None:
                methods = static[rule.pattern] = {}
                all_methods.append(methods)
        else:
            if root is None:
                root = _node()
            node = root
            methods = None
            for part in rule.parts:
                if type(part) is str:
                    child = node[STATIC].get(part)
                    if child is None:
                        child = node[STATIC][part] = _node()
                    node = child
                    continue
                kind, name = part
                converter = converters[kind]
                if converter == "path":
                    if node[CATCHALL] is None:
                        node[CATCHALL] = (name, {})
                        all_methods.append(node[CATCHALL][1])
                    methods = node[CATCHALL][1]
                    break
                key = None if converter is None else kind  # None: any non-empty segment
                for known_key, known_name, child in node[PARAMS]:
                    if known_key == key and known_name == name:
                        node = child
                        break
                else:
                    child = _node()
                    node[PARAMS].append((key, name, child))
                    node = child
            if methods is None:
                if node[METHODS] is None:
                    node[METHODS] = {}
                    all_methods.append(node[METHODS])
                methods = node[METHODS]
        for method in rule.methods:
            methods[method] = number
    for methods in all_methods:
        if "GET" in methods and "HEAD" not in methods:
            methods["HEAD"] = methods["GET"]
    return marshal.dumps((static, root))


def load_template(blob: bytes):
    """Make the calling thread's own ``(static, root)`` from a template."""
    return marshal.loads(blob)


def walk(node, parts, index, params, converters):
    """Match ``parts[index:]`` below ``node``. Returns the methods dict or None.

    ``converters`` maps a converter name to the calling thread's own copy of
    the converter function.
    """
    if index == len(parts):
        return node[3]
    segment = parts[index]
    child = node[0].get(segment)
    if child is not None:
        found = walk(child, parts, index + 1, params, converters)
        if found is not None:
            return found
    if segment:
        for kind, name, child in node[1]:
            if kind is None:
                value = segment
            else:
                value = converters[kind](segment)
                if value is NoMatch:
                    continue
            found = walk(child, parts, index + 1, params, converters)
            if found is not None:
                params[name] = value
                return found
    catchall = node[2]
    if catchall is not None:
        rest = "/".join(parts[index:])
        if rest:
            params[catchall[0]] = rest
            return catchall[1]
    return None

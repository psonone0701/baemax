"""JSON encode/decode with one encoder and one decoder per thread.

``json.dumps`` builds a new encoder on every call and goes through objects
shared by all threads. Measured on CPython 3.14t for a small dict:

    json.dumps            2187 ns, 2.8x on 4 cores
    per-thread C encoder   864 ns, 3.9x on 4 cores

so baemax keeps one C encoder and one scanner per thread and reuses them.
"""

import dataclasses
import datetime
import decimal
import json
import uuid
from json import encoder as _json_encoder

from ._state import _tl


def json_default(obj):
    """Encode common non-JSON types: dates, UUID, Decimal, sets, dataclasses."""
    if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
        return obj.isoformat()
    if isinstance(obj, (uuid.UUID, decimal.Decimal)):
        return str(obj)
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    to_json = getattr(obj, "__json__", None)
    if to_json is not None:
        return to_json()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def make_dumps(default=None):
    """Build a ``dumps(obj) -> str`` function owned by the calling thread."""
    if default is None:
        default = json_default
    make_encoder = _json_encoder.c_make_encoder
    if make_encoder is None:  # no C accelerator: fall back to the stdlib call

        def dumps(obj):
            return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, default=default)

        return dumps

    # markers=None turns off the circular-reference check (a cycle then ends in
    # RecursionError instead of ValueError), which is what makes reuse possible.
    encode = make_encoder(
        None, default, _json_encoder.encode_basestring, None, ":", ",", False, False, True
    )
    join = "".join

    def dumps(obj):
        return join(encode(obj, 0))

    return dumps


def make_loads():
    """Build a ``loads(bytes | str) -> object`` function owned by the calling thread."""
    scan = json.JSONDecoder().scan_once

    def loads(data):
        if type(data) is not str:
            data = bytes(data).decode("utf-8")
        text = data.strip(" \t\n\r﻿")
        if not text:
            raise ValueError("empty body")
        try:
            value, end = scan(text, 0)
        except StopIteration:
            raise ValueError("not valid JSON") from None
        if end != len(text):
            raise ValueError("extra data after the JSON value")
        return value

    return loads


def dumps(obj) -> str:
    """Compact JSON text for ``obj``, using this thread's encoder."""
    try:
        encode = _tl.dumps
    except AttributeError:
        encode = _tl.dumps = make_dumps()
    return encode(obj)


def loads(data):
    """Parse JSON from bytes or str, using this thread's decoder."""
    try:
        decode = _tl.loads
    except AttributeError:
        decode = _tl.loads = make_loads()
    return decode(data)

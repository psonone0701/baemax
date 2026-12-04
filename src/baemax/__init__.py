"""baemax: a Flask-style web framework for free-threaded Python.

Handlers are plain blocking functions. Each request runs on a real thread,
and on a free-threaded build (python3.14t) those threads run in parallel on
every core, so there is no ``async`` / ``await`` anywhere.
"""

from ._ft import FREE_THREADED_BUILD, gil_enabled, shared
from ._state import g, request
from .app import Baemax, Blueprint, State
from .helpers import (
    gather, render_template, render_template_string, send_file, send_from_directory, spawn, url_for,
)
from .http import Headers, MultiDict
from .inject import Body, Cookie, Depends, File, Form, Header, Path, Query, RequestValidationError
from .jsonx import dumps, loads
from ._request import FileStorage, Request
from ._response import HTTPError, Response, abort, jsonify, make_response, redirect
from .server import Server
from .testing import TestClient

__version__ = "0.1.0"

__all__ = [
    "Baemax", "Blueprint", "Body", "Cookie", "Depends", "FREE_THREADED_BUILD", "File", "FileStorage",
    "Form", "HTTPError", "Header", "Headers", "MultiDict", "Path", "Query", "Request",
    "RequestValidationError", "Response", "Server", "State", "TestClient", "abort", "dumps", "g",
    "gather", "gil_enabled", "jsonify", "loads", "make_response", "redirect", "render_template",
    "render_template_string", "request", "send_file", "send_from_directory", "shared", "spawn",
    "url_for",
]

"""The application object, blueprints and the per-thread dispatcher."""

import os
import sys
import threading
import traceback
import uuid
from urllib.parse import quote

from ._ft import replicate, shared
from ._state import _tl, g
from .jsonx import make_dumps, make_loads
from ._request import Request
from ._response import (
    HTTPError, Response, error_response, make_response, redirect,
)
from .inject import analyze, bind
from .routing import DEFAULT_CONVERTERS, Rule, build_template, build_url, load_template, parse_rule, walk

_SAFE_PATH = "/:@!$&'()*+,;=-._~"


class State:
    """Application-wide objects: ``app.state.db = make_pool()``.

    Whatever is stored here is marked with ``baemax.shared``, so reading it
    from many request threads at once does not slow them down.
    """

    def __setattr__(self, name, value):
        object.__setattr__(self, name, shared(value))

    def get(self, name, default=None):
        return self.__dict__.get(name, default)

    def __contains__(self, name):
        return name in self.__dict__

    def __repr__(self):
        return f"State({self.__dict__!r})"


class _Overrides(dict):
    """``app.dependency_overrides``: replace a dependency, typically in tests.

    ``app.dependency_overrides[get_db] = fake_db``. Changing it rebuilds the
    per-thread call plans.
    """

    def __init__(self, app):
        dict.__init__(self)
        self._app = app

    def __setitem__(self, key, value):
        dict.__setitem__(self, key, value)
        self._app._changed()

    def __delitem__(self, key):
        dict.__delitem__(self, key)
        self._app._changed()

    def clear(self):
        dict.clear(self)
        self._app._changed()

    def pop(self, key, *default):
        value = dict.pop(self, key, *default)
        self._app._changed()
        return value

    def update(self, *args, **kwargs):
        dict.update(self, *args, **kwargs)
        self._app._changed()


_PATH_TYPES = {"string": str, "str": str, "int": int, "float": float, "uuid": uuid.UUID, "path": str}


class _Routes:
    """Route decorators shared by Baemax and Blueprint."""

    def add_url_rule(self, rule, endpoint=None, view_func=None, methods=None, **options):
        raise NotImplementedError

    def route(self, rule, methods=None, endpoint=None, **options):
        """Register a handler: ``@app.route("/users/<int:id>", methods=["GET", "POST"])``.

        Options: ``status_code=201`` sets the status of a normal return, and
        ``response_model=Model`` validates and filters the returned value
        (a ``-> Model`` return annotation does the same).
        """

        def decorator(func):
            self.add_url_rule(rule, endpoint, func, methods, **options)
            return func

        return decorator

    def get(self, rule, **options):
        return self.route(rule, methods=("GET",), **options)

    def post(self, rule, **options):
        return self.route(rule, methods=("POST",), **options)

    def put(self, rule, **options):
        return self.route(rule, methods=("PUT",), **options)

    def patch(self, rule, **options):
        return self.route(rule, methods=("PATCH",), **options)

    def delete(self, rule, **options):
        return self.route(rule, methods=("DELETE",), **options)

    def before_request(self, func):
        """Run before every request. Returning a value sends it as the response."""
        self._before.append(func)
        self._changed()
        return func

    def after_request(self, func):
        """Run after every request with the response; return it (or a new one)."""
        self._after.append(func)
        self._changed()
        return func

    def _changed(self):
        pass


class Blueprint(_Routes):
    """A group of routes that is mounted on an app under a URL prefix."""

    def __init__(self, name, url_prefix=""):
        self.name = name
        self.url_prefix = url_prefix or ""
        self._routes = []
        self._before = []
        self._after = []

    def add_url_rule(self, rule, endpoint=None, view_func=None, methods=None, **options):
        if view_func is None:
            raise TypeError("add_url_rule needs a view function")
        self._routes.append((rule, endpoint or view_func.__name__, view_func, methods, options))


class Baemax(_Routes):
    """A baemax application.

    ::

        from baemax import Baemax, request

        app = Baemax()

        @app.get("/hello/<name>")
        def hello(name):
            return {"hello": name}

        app.run(port=8000)

    Handlers are plain functions. They may block (database calls, file I/O,
    ``time.sleep``): each request runs on its own thread, and on free-threaded
    Python those threads run in parallel on every core.
    """

    def __init__(self, import_name=None, *, static_folder=None, static_url_path="/static",
                 template_folder="templates", debug=False, lifespan=None,
                 max_body_size=16 * 1024 * 1024, json_default=None):
        self.import_name = import_name
        self.debug = debug
        self.testing = False
        self.config = {}
        self.state = shared(State())
        self.lifespan = lifespan
        self.max_body_size = max_body_size
        self.json_default = json_default
        self.converters = dict(DEFAULT_CONVERTERS)
        self.template_folder = template_folder
        self.root_path = self._find_root(import_name)
        self._rules = []
        self._by_endpoint = {}
        self._before = []
        self._after = []
        self._teardown = []
        self._middlewares = []
        self._error_codes = {}
        self._error_types = {}
        self._startup = []
        self._shutdown = []
        self._lifespan_cm = None
        self._started = False
        self._binder = bind  # builds the per-thread call plan of a route (see inject.py)
        self._specs = {}
        self._spec_lock = threading.Lock()
        self._template = None  # (version, marshal bytes) of the route table
        self._version = 0
        self.dependency_overrides = _Overrides(self)
        self._jinja = None
        self.static_folder = None
        if static_folder:
            self.static_folder = os.path.join(self.root_path, static_folder)
            self.add_url_rule(static_url_path.rstrip("/") + "/<path:filename>", "static", self._send_static)
        shared(self)

    @staticmethod
    def _find_root(import_name):
        module = sys.modules.get(import_name) if import_name else None
        path = getattr(module, "__file__", None)
        return os.path.dirname(os.path.abspath(path)) if path else os.getcwd()

    def _changed(self):
        self._version += 1
        self._specs = {}

    def _spec_for(self, rule):
        """The analysed signature of a route's handler (None for plain handlers).

        Built once and shared by every thread: analysing a signature and
        creating Pydantic validators is the expensive part.
        """
        specs = self._specs
        key = id(rule)
        if key in specs:
            return specs[key]
        with self._spec_lock:
            if key not in specs:
                path_types = {}
                for part in rule.parts:
                    if type(part) is tuple:
                        path_types[part[1]] = _PATH_TYPES.get(part[0])
                specs[key] = analyze(rule.func, path_types, rule.options)
            return specs[key]

    def _router_template(self) -> bytes:
        """The route table as marshal bytes (see routing.build_template), built once."""
        cached = self._template
        if cached is not None and cached[0] == self._version:
            return cached[1]
        with self._spec_lock:
            blob = build_template(self._rules, self.converters)
            self._template = (self._version, blob)
            return blob

    def prepare(self):
        """Analyse every route now. The server calls this before it starts threads.

        A mistake in a handler's signature then stops the start instead of
        failing the first request, and worker threads find the Pydantic
        validators already built.
        """
        for rule in self._rules:
            self._spec_for(rule)
        self._router_template()

    # -- routes ---------------------------------------------------------------

    def add_url_rule(self, rule, endpoint=None, view_func=None, methods=None, *, _blueprint=None, **options):
        if view_func is None:
            raise TypeError("add_url_rule needs a view function")
        endpoint = endpoint or view_func.__name__
        methods = frozenset(m.upper() for m in (methods or ("GET",)))
        parts = parse_rule(rule, self.converters)
        for existing in self._rules:
            if existing.pattern == rule and existing.methods & methods:
                raise ValueError(
                    f"{sorted(existing.methods & methods)} {rule} is already handled by {existing.endpoint!r}"
                )
        unknown = set(options) - {"status_code", "response_model"}
        if unknown:
            raise TypeError(f"unknown route option(s): {', '.join(sorted(unknown))}")
        new_rule = Rule(rule, parts, methods, endpoint, view_func, _blueprint)
        new_rule.options = options
        self._rules.append(new_rule)
        self._by_endpoint.setdefault(endpoint, new_rule)
        self._changed()
        return new_rule

    def register_blueprint(self, blueprint, url_prefix=None):
        prefix = blueprint.url_prefix if url_prefix is None else url_prefix
        prefix = prefix.rstrip("/")
        for rule, endpoint, func, methods, options in blueprint._routes:
            self.add_url_rule(prefix + rule, f"{blueprint.name}.{endpoint}", func, methods,
                              _blueprint=blueprint, **options)

    def url_for(self, endpoint, **values):
        """Build the URL of an endpoint: ``app.url_for("user", id=7)`` -> ``/users/7``."""
        rule = self._by_endpoint.get(endpoint)
        if rule is None:
            raise KeyError(f"no route with endpoint {endpoint!r}")
        return build_url(rule, values)

    # -- hooks ----------------------------------------------------------------

    def teardown_request(self, func):
        """Run at the very end of every request, with the unhandled exception or None."""
        self._teardown.append(func)
        self._changed()
        return func

    def add_middleware(self, middleware, **options):
        """Add a middleware.

        ``middleware`` is a function ``(request, call_next) -> response``, one
        of the objects in ``baemax.middleware``, or such a class with its
        settings as keyword arguments::

            app.add_middleware(RequestLogger())
            app.add_middleware(CORS, allow_origins=["https://app.example.com"])

        The first middleware added is the outermost one: it sees the request
        first and the response last.
        """
        if isinstance(middleware, type):
            middleware = middleware(**options)
        elif options:
            raise TypeError("settings are only accepted together with a middleware class")
        if not callable(middleware) and not hasattr(middleware, "for_thread"):
            raise TypeError("a middleware must be callable as middleware(request, call_next)")
        install = getattr(middleware, "install", None)
        if install is not None:
            install(self)  # lets a middleware also register hooks or error handlers
        self._middlewares.append(shared(middleware))
        self._changed()
        return middleware

    def middleware(self, func):
        """Decorator form of add_middleware::

            @app.middleware
            def timing(request, call_next):
                start = time.perf_counter()
                response = call_next(request)
                response.headers["X-Time"] = f"{time.perf_counter() - start:.6f}"
                return response
        """
        self.add_middleware(func)
        return func

    def errorhandler(self, code_or_exception):
        """Handle an HTTP status (``404``) or an exception class."""

        def decorator(func):
            self.register_error_handler(code_or_exception, func)
            return func

        return decorator

    def register_error_handler(self, code_or_exception, func):
        if isinstance(code_or_exception, int):
            self._error_codes[int(code_or_exception)] = func
        elif isinstance(code_or_exception, type) and issubclass(code_or_exception, BaseException):
            self._error_types[code_or_exception] = func
        else:
            raise TypeError("errorhandler takes an HTTP status code or an exception class")
        self._changed()

    # -- startup and shutdown -------------------------------------------------

    def on_startup(self, func):
        """Run once before the server accepts requests."""
        self._startup.append(func)
        return func

    def on_shutdown(self, func):
        """Run once after the server has stopped handling requests."""
        self._shutdown.append(func)
        return func

    def startup(self):
        """Run startup hooks and enter the lifespan. Called by run() and the test client."""
        if self._started:
            return
        self._started = True
        for func in self._startup:
            func()
        if self.lifespan is not None:
            manager = self.lifespan(self)
            produced = manager.__enter__()
            self._lifespan_cm = manager
            if isinstance(produced, dict):
                for name, value in produced.items():
                    setattr(self.state, name, value)

    def shutdown(self):
        """Leave the lifespan and run shutdown hooks."""
        if not self._started:
            return
        self._started = False
        manager, self._lifespan_cm = self._lifespan_cm, None
        try:
            if manager is not None:
                manager.__exit__(None, None, None)
        finally:
            for func in reversed(self._shutdown):
                try:
                    func()
                except Exception:
                    traceback.print_exc()

    # -- running --------------------------------------------------------------

    def _get_dispatcher(self):
        """The dispatcher of the calling thread, built on first use."""
        try:
            cache = _tl.dispatchers
        except AttributeError:
            cache = _tl.dispatchers = {}
        key = id(self)
        found = cache.get(key)
        if found is None or found.version != self._version:
            found = cache[key] = Dispatcher(self)
        _tl.app = self
        _tl.dumps = found.dumps
        return found

    def dispatch(self, request) -> Response:
        """Handle one Request object in the calling thread and return the Response."""
        return self._get_dispatcher().handle(request)

    def test_client(self):
        from .testing import TestClient

        return TestClient(self)

    def run(self, host="127.0.0.1", port=8000, *, debug=None, **options):
        """Start the built-in threaded server and block until it is stopped.

        See ``baemax.Server`` for the options (``threads``, ``max_threads``,
        ``access_log``, timeouts...).
        """
        from .server import Server

        if debug is not None:
            self.debug = debug
        Server(self, host, port, **options).serve_forever()

    def _send_static(self, filename):
        from .helpers import send_from_directory

        return send_from_directory(self.static_folder, filename)

    # -- WSGI -----------------------------------------------------------------

    def wsgi_app(self, environ, start_response):
        """WSGI entry point, so the app also runs under any WSGI server."""
        headers = {}
        for key, value in environ.items():
            if key.startswith("HTTP_"):
                headers[key[5:].replace("_", "-").lower()] = value
        if environ.get("CONTENT_TYPE"):
            headers["content-type"] = environ["CONTENT_TYPE"]
        length = environ.get("CONTENT_LENGTH") or ""
        body = b""
        if length.isdigit():
            headers["content-length"] = length
            if int(length) > self.max_body_size:
                resp = error_response(413)
                start_response("413 Content Too Large", resp.headers.items() + [("Content-Length", str(len(resp.body)))])
                return [resp.body]
            body = environ["wsgi.input"].read(int(length))
        raw_path = (environ.get("SCRIPT_NAME", "") + environ.get("PATH_INFO", "")) or "/"
        target = quote(raw_path.encode("latin-1"), safe=_SAFE_PATH)
        if environ.get("QUERY_STRING"):
            target += "?" + environ["QUERY_STRING"]
        req = Request(environ["REQUEST_METHOD"], target, headers, body, environ.get("REMOTE_ADDR"))
        req.scheme = environ.get("wsgi.url_scheme", "http")
        resp = self._get_dispatcher().handle(req)
        from .http import phrase

        out = resp.headers.items()
        if resp.stream is None:
            out = [item for item in out if item[0].lower() != "content-length"]
            out.append(("Content-Length", str(len(resp.body))))
        start_response(f"{int(resp.status)} {phrase(resp.status)}", out)
        if resp.stream is not None:
            return (chunk.encode("utf-8") if isinstance(chunk, str) else chunk for chunk in resp.stream)
        return [b"" if environ["REQUEST_METHOD"] == "HEAD" else resp.body]

    def __call__(self, environ, start_response):
        return self.wsgi_app(environ, start_response)


class Dispatcher:
    """Routes and runs requests for ONE thread.

    Every worker thread has its own Dispatcher, with its own routing tables,
    its own copies of the handler and hook functions and its own JSON encoder.
    Handling a request therefore touches no object that another thread is
    using, which is what lets throughput grow with the core count.

    Creating one is cheap whatever the size of the app: the routing tables
    come from a template (a few microseconds), and a handler is copied for
    this thread only when this thread first serves its route. That is what
    lets the thread pool grow quickly.
    """

    def __init__(self, app):
        self.app = app
        self.version = app._version
        self.debug = bool(app.debug)
        self.testing = bool(app.testing)
        self.rules = app._rules  # shared; read only when a route is first used in this thread
        self.static, self.root = load_template(app._router_template())
        self.converters = {name: replicate(func) for name, func in app.converters.items() if callable(func)}
        self.scopes = {}
        self.before = [replicate(f) for f in app._before]
        self.after = [replicate(f) for f in reversed(app._after)]
        self.teardown = [replicate(f) for f in reversed(app._teardown)]
        self.err_codes = {code: replicate(f) for code, f in app._error_codes.items()}
        self.err_types = {cls: replicate(f) for cls, f in app._error_types.items()}
        self.dumps = make_dumps(replicate(app.json_default) if app.json_default else None)
        if not hasattr(_tl, "loads"):
            _tl.loads = make_loads()

        chain = self.core
        for middleware in reversed(app._middlewares):
            # Built-in middleware hands each thread its own function.
            make = getattr(middleware, "for_thread", None)
            chain = _wrap_middleware(make() if make is not None else replicate(middleware), chain)
        self.chain = chain

        # g is a threading.local; keep this thread's dict to reset it cheaply.
        store = g.__dict__
        store.clear()
        self.gbase = {"get": store.get, "pop": store.pop, "setdefault": store.setdefault}
        store.update(self.gbase)
        self.gdict = store

    # -- request path ---------------------------------------------------------

    def handle(self, req) -> Response:
        _tl.request = req
        store = self.gdict
        if len(store) != 3:
            store.clear()
            store.update(self.gbase)
        try:
            resp = self.chain(req)
        except Exception as exc:  # raised by a middleware
            if self.testing:
                raise
            resp = self._unhandled(req, exc)
        if self.teardown:
            for hook in self.teardown:
                try:
                    hook(req._error)
                except Exception:
                    traceback.print_exc()
        return resp

    def core(self, req) -> Response:
        try:
            rv = None
            for hook in self.before:
                rv = hook()
                if rv is not None:
                    break
            if rv is None:
                rv = self._view(req)
            resp = rv if type(rv) is Response else make_response(rv)
        except Exception as exc:
            resp = self._on_exception(req, exc)
        if self.after:
            try:
                for hook in self.after:
                    out = hook(resp)
                    if out is not None:
                        resp = out
            except Exception as exc:
                resp = self._on_exception(req, exc)
        return resp

    def _view(self, req):
        path = req.path
        methods = self.static.get(path)
        if methods is None:
            root = self.root
            if root is not None:
                params = {}
                methods = walk(root, path.split("/"), 1, params, self.converters)
                if params and methods is not None:
                    req._view_args = params
            if methods is None:
                return self._not_found(req, path)
        entry = methods.get(req.method)
        if entry is None:
            return self._method_not_allowed(req, methods)
        if type(entry) is int:  # a route number: first use of this route in this thread
            entry = self._materialize(methods, entry)
        func, req.endpoint, scope, plan = entry
        if scope is None and plan is None:
            args = req._view_args
            return func(**args) if args else func()
        return self._call_slow(req, func, scope, plan)

    def _materialize(self, methods, number):
        """Build this thread's entry for a route: (handler copy, endpoint, blueprint hooks, plan)."""
        rule = self.rules[number]
        app = self.app
        func = replicate(rule.func)
        binder = app._binder
        plan = binder(app, rule, func) if binder is not None else None
        blueprint = rule.blueprint
        scope = None
        if blueprint is not None:
            scopes = self.scopes
            if blueprint not in scopes:
                before = [replicate(f) for f in blueprint._before]
                after = [replicate(f) for f in reversed(blueprint._after)]
                scopes[blueprint] = (before, after) if before or after else None
            scope = scopes[blueprint]
        entry = (func, sys.intern(rule.endpoint), scope, plan)
        for method, value in list(methods.items()):
            if type(value) is int and value == number:
                methods[method] = entry
        return entry

    def _call_slow(self, req, func, scope, plan):
        if scope is not None:
            for hook in scope[0]:
                rv = hook()
                if rv is not None:
                    return self._scoped_after(rv, scope)
        args = req._view_args
        if plan is not None:
            rv = plan(req, args)
        else:
            rv = func(**args) if args else func()
        if scope is not None:
            return self._scoped_after(rv, scope)
        return rv

    @staticmethod
    def _scoped_after(rv, scope):
        hooks = scope[1]
        if not hooks:
            return rv
        resp = rv if type(rv) is Response else make_response(rv)
        for hook in hooks:
            out = hook(resp)
            if out is not None:
                resp = out
        return resp

    # -- errors ---------------------------------------------------------------

    def _not_found(self, req, path):
        if path[-1:] != "/":
            alt = path + "/"
            root = self.root
            if alt in self.static or (
                    root is not None and walk(root, alt.split("/"), 1, {}, self.converters) is not None):
                target = quote(alt, safe=_SAFE_PATH)
                if req.query_string:
                    target += "?" + req.query_string
                return redirect(target, 308)
        return self._error(404)

    def _method_not_allowed(self, req, methods):
        allow = ", ".join(sorted(set(methods) | {"OPTIONS"}))
        if req.method == "OPTIONS":
            return Response(b"", 200, {"Allow": allow})
        return self._error(405, None, {"Allow": allow})

    def _error(self, status, description=None, headers=None):
        handler = self.err_codes.get(status)
        if handler is None and not self.err_types:
            return error_response(status, description, headers)
        exc = HTTPError(status, description, headers)
        if handler is None:
            handler = self._handler_for(exc)
            if handler is None:
                return exc.get_response()
        return make_response(handler(exc))

    def _handler_for(self, exc):
        """The registered handler that fits ``exc`` best, or None.

        The exception's own class comes first, then its parent classes. A
        handler for a status code ranks just above the general HTTPError
        class, so ``errorhandler(404)`` wins over ``errorhandler(Exception)``.
        """
        types = self.err_types
        is_http = isinstance(exc, HTTPError)
        if not types:
            return self.err_codes.get(exc.status) if is_http else None
        for cls in type(exc).__mro__:
            if is_http and cls is HTTPError:
                handler = self.err_codes.get(exc.status)
                if handler is not None:
                    return handler
            handler = types.get(cls)
            if handler is not None:
                return handler
        return None

    def _on_exception(self, req, exc):
        if isinstance(exc, HTTPError):
            if exc.response is not None:
                return exc.response
            handler = self._handler_for(exc)
            if handler is None:
                return exc.get_response()
        else:
            handler = self._handler_for(exc)
            if handler is None:
                if self.testing:
                    raise exc
                return self._unhandled(req, exc)
        try:
            return make_response(handler(exc))
        except Exception as second:
            if self.testing:
                raise
            return self._unhandled(req, second)

    def _unhandled(self, req, exc):
        req._error = exc
        text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        sys.stderr.write(f"baemax: unhandled error in {req.method} {req.path}\n{text}")
        handler = self.err_codes.get(500)
        if handler is not None:
            try:
                return make_response(handler(exc))
            except Exception:
                traceback.print_exc()
        if self.debug:
            return Response(text, 500, content_type="text/plain; charset=utf-8")
        return error_response(500)


def _wrap_middleware(middleware, call_next):
    def call(req):
        rv = middleware(req, call_next)
        return rv if type(rv) is Response else make_response(rv)

    return call

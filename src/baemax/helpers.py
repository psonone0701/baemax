"""File responses, templates, url_for and helpers for running work on other threads."""

import mimetypes
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime

from ._state import _tl
from .http import http_date
from ._response import HTTPError, Response

_CHUNK = 256 * 1024


def url_for(endpoint, **values):
    """URL of an endpoint of the current app: ``url_for("user", id=7)``."""
    try:
        app = _tl.app
    except AttributeError:
        raise RuntimeError("url_for() needs an active request; use app.url_for() elsewhere") from None
    return app.url_for(endpoint, **values)


# -- files ---------------------------------------------------------------------

def _read_file(path, size):
    with open(path, "rb") as handle:
        remaining = size
        while remaining > 0:
            chunk = handle.read(min(_CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def send_file(path, mimetype=None, as_attachment=False, download_name=None, max_age=None):
    """Send a file from disk, with Last-Modified / ETag and 304 support."""
    try:
        info = os.stat(path)
    except OSError:
        raise HTTPError(404) from None
    if not os.path.isfile(path):
        raise HTTPError(404)
    if mimetype is None:
        mimetype = mimetypes.guess_type(download_name or path)[0] or "application/octet-stream"
    etag = f'"{int(info.st_mtime)}-{info.st_size}"'
    headers = {"Last-Modified": http_date(info.st_mtime), "ETag": etag}
    if max_age is not None:
        headers["Cache-Control"] = f"public, max-age={int(max_age)}"
    if as_attachment:
        name = (download_name or os.path.basename(path)).replace('"', "")
        headers["Content-Disposition"] = f'attachment; filename="{name}"'

    request = getattr(_tl, "request", None)
    if request is not None:
        seen = request._hd.get("if-none-match")
        if seen is not None:
            if etag in seen or seen.strip() == "*":
                return Response(b"", 304, headers, mimetype=mimetype)
        else:
            since = request._hd.get("if-modified-since")
            if since:
                try:
                    if int(info.st_mtime) <= parsedate_to_datetime(since).timestamp():
                        return Response(b"", 304, headers, mimetype=mimetype)
                except (TypeError, ValueError):
                    pass
    if info.st_size <= _CHUNK:
        with open(path, "rb") as handle:
            return Response(handle.read(), 200, headers, mimetype=mimetype)
    headers["Content-Length"] = str(info.st_size)
    return Response(_read_file(path, info.st_size), 200, headers, mimetype=mimetype)


def send_from_directory(directory, filename, **options):
    """Send ``directory/filename``, refusing any path that escapes ``directory``."""
    if not filename or "\x00" in filename or filename.startswith(("/", "\\")):
        raise HTTPError(404)
    parts = filename.replace("\\", "/").split("/")
    if ".." in parts:
        raise HTTPError(404)
    root = os.path.realpath(directory)
    full = os.path.realpath(os.path.join(root, *parts))
    if full != root and not full.startswith(root + os.sep):
        raise HTTPError(404)
    return send_file(full, **options)


# -- templates (optional: needs jinja2) ----------------------------------------

def _jinja_env(app):
    if app._jinja is None:
        try:
            import jinja2
        except ImportError:
            raise RuntimeError("render_template needs Jinja2: pip install 'baemax[templates]'") from None
        from ._state import g, request

        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(os.path.join(app.root_path, app.template_folder)),
            autoescape=jinja2.select_autoescape(["html", "htm", "xml"], default_for_string=True),
        )
        env.globals.update(url_for=url_for, request=request, g=g, config=app.config)
        app._jinja = env
    return app._jinja


def render_template(name, **context):
    """Render a Jinja2 template from the app's template folder."""
    return _jinja_env(_tl.app).get_template(name).render(**context)


def render_template_string(source, **context):
    return _jinja_env(_tl.app).from_string(source).render(**context)


# -- threads instead of await --------------------------------------------------

_pool = None
_pool_lock = threading.Lock()


def _executor():
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                workers = max(32, 8 * (os.process_cpu_count() or 1))
                _pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="baemax-task")
    return _pool


def spawn(func, *args, **kwargs):
    """Run ``func`` on another thread and return a Future.

    Inside the new thread ``baemax.request`` still refers to the request that
    called ``spawn``. Use ``.result()`` to wait for the value, or ignore the
    future to run something in the background after responding.
    """
    request = getattr(_tl, "request", None)
    app = getattr(_tl, "app", None)

    def run():
        if request is not None:
            _tl.request = request
        if app is not None:
            _tl.app = app
        try:
            return func(*args, **kwargs)
        finally:
            _tl.__dict__.pop("request", None)

    return _executor().submit(run)


def gather(*funcs, timeout=None):
    """Run several functions at the same time and return their results in order.

    This is the thread version of ``asyncio.gather``::

        user, orders = gather(lambda: load_user(id), lambda: load_orders(id))

    On free-threaded Python the functions really run in parallel, so it speeds
    up CPU work as well as waiting. The first function runs on the calling
    thread. If one raises, that exception is raised here. Avoid calling
    ``gather`` from inside a function that is itself run by ``gather``.
    """
    if not funcs:
        return []
    futures = [spawn(func) for func in funcs[1:]]
    results = [funcs[0]()]
    for future in futures:
        results.append(future.result(timeout))
    return results

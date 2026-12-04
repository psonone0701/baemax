"""Helpers for free-threaded (no-GIL) CPython.

Without the GIL, threads run Python code in parallel, but an object that many
threads touch at the same moment still has ONE reference count, and the cores
fight over the cache line that holds it. Measured on CPython 3.14t (4 cores):
loading a shared global dict costs ~70 ns alone and ~580 ns when 4 threads do
it together, so 4 threads end up slower than 1.

baemax avoids that on its request path in three ways, all implemented here:

* ``replicate``  gives each worker thread its own copy of a handler function,
* ``own_int`` / ``own_float`` give a thread its own copy of a number,
* ``shared``     switches a long-lived object to deferred reference counting,
  which lets the interpreter load it without touching the count.
"""

import sys
import sysconfig
import types

FREE_THREADED_BUILD = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))


def gil_enabled() -> bool:
    """True when this process is running with the GIL."""
    check = getattr(sys, "_is_gil_enabled", None)
    return True if check is None else bool(check())


try:
    import ctypes

    _enable_deferred = ctypes.pythonapi.PyUnstable_Object_EnableDeferredRefcount
    _enable_deferred.argtypes = [ctypes.py_object]
    _enable_deferred.restype = ctypes.c_int
except Exception:  # API missing (older Python) or ctypes unavailable
    _enable_deferred = None


def shared(obj):
    """Mark a long-lived object that many threads read, and return it.

    Use it for objects that live as long as the process and are reached from
    many request threads: a connection pool, a service object, a config
    object, a module-level lookup table::

        pool = baemax.shared(ConnectionPool(...))

    On free-threaded CPython this enables deferred reference counting, so
    ``pool.get()`` from 8 threads no longer makes the cores fight over
    ``pool``'s reference count. The object is then freed only by the garbage
    collector, so do not use it for short-lived objects. It only applies to
    container-like objects (instances, dicts, lists); for str, bytes and
    numbers it does nothing. On builds with the GIL it does nothing at all.
    """
    if _enable_deferred is not None:
        try:
            _enable_deferred(obj)
        except Exception:
            pass
    return obj


def own_int(value) -> int:
    """A new int object owned by the calling thread (same value)."""
    return int(str(int(value)))


def own_float(value) -> float:
    """A new float object owned by the calling thread (same value)."""
    return float(repr(float(value)))


_closures_done = {}  # id(func) -> func, for closures already marked (kept alive so ids stay unique)


def _share_closure(func, depth=0):
    """Mark the closure cells of ``func`` as shared, without changing them.

    Every call of a closure loads its cells, and a decorator's wrapper loads
    the function it wraps from a cell. Those are single objects used by all
    threads, so they get deferred reference counting. Behaviour is unchanged:
    the threads still see the very same cells and contents. Done once per
    function, not once per thread.
    """
    cells = func.__closure__
    if not cells or id(func) in _closures_done:
        return
    _closures_done[id(func)] = func
    for cell in cells:
        shared(cell)
        try:
            inner = cell.cell_contents
        except ValueError:  # empty cell
            continue
        if type(inner) is types.FunctionType:
            shared(inner)
            if depth < 8:
                _share_closure(inner, depth + 1)


def replicate(func):
    """Return a copy of ``func`` owned by the calling thread.

    The copy shares the code, globals, defaults and closure cells of the
    original, so it behaves the same; only the function object itself is new.
    Calling a thread's own copy touches no shared reference count. Anything
    that is not a plain Python function or bound method is returned as is.

    The copy is only ever *called* by baemax. Its name, qualname, module and
    docstring come from the code object, and extra attributes set on the
    original (``func.x = ...``) are deliberately not copied: writing
    attributes to a function is slow when many threads start at once, and
    nothing reads them from the copy.
    """
    kind = type(func)
    if kind is types.FunctionType:
        _share_closure(func)
        clone = types.FunctionType(
            func.__code__, func.__globals__, func.__name__, func.__defaults__, func.__closure__
        )
        if func.__kwdefaults__:
            clone.__kwdefaults__ = dict(func.__kwdefaults__)
        return clone
    if kind is types.MethodType and type(func.__func__) is types.FunctionType:
        return types.MethodType(replicate(func.__func__), func.__self__)
    return func

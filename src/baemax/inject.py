"""Typed parameters, dependency injection and Pydantic models.

A handler may declare what it needs in its signature::

    class Item(BaseModel):
        name: str
        price: float

    def get_db():
        db = connect()
        try:
            yield db            # the code after yield runs when the request is done
        finally:
            db.close()

    @app.post("/items/<int:item_id>", status_code=201)
    def create(item_id: int, item: Item, notify: bool = False, db=Depends(get_db)) -> Item:
        ...
        return item

How a parameter is filled:

* its name appears in the URL rule          -> the path value
* default or Annotated has ``Depends(f)``   -> the result of calling ``f``
* annotated ``Request``                     -> the request object
* a Pydantic model, dataclass or dict type  -> the JSON body, validated
* ``Query() / Header() / Cookie() / Form() / File() / Body()`` markers say so explicitly
* anything else                             -> a query string parameter

Invalid input gives a 422 response listing every problem.

The signature is analysed once per route. Each worker thread then builds its
own small "plan" from that analysis, holding its own references to the
validators, so validating a request touches no object shared between threads.
Handlers that only take URL parameters (the plain Flask style) get no plan at
all and keep the direct call path.
"""

import dataclasses
import inspect
import traceback
import typing

from ._ft import replicate
from ._request import FileStorage, Request
from ._response import HTTPError, Response, _json_response, make_response

try:  # Pydantic is optional
    import pydantic
    from pydantic import BaseModel, TypeAdapter
    from pydantic_core import ValidationError
except ImportError:  # pragma: no cover - exercised only without pydantic
    pydantic = None
    BaseModel = None
    TypeAdapter = None

    class ValidationError(Exception):
        """Placeholder: never raised when Pydantic is not installed."""


class Required:
    """Marker: the parameter has no default."""


class Depends:
    """Declare a dependency: ``db=Depends(get_db)``.

    The dependency is a function (or class). Its own parameters are filled the
    same way a handler's are, so dependencies can depend on other dependencies.
    A generator function may ``yield`` the value once; the code after the yield
    runs when the handler has finished, also if it raised. Within one request a
    dependency is called once and its value reused (``use_cache=False`` to
    turn that off).
    """

    __slots__ = ("dependency", "use_cache")

    def __init__(self, dependency, *, use_cache=True):
        self.dependency = dependency
        self.use_cache = use_cache

    def __repr__(self):
        return f"Depends({getattr(self.dependency, '__name__', self.dependency)!r})"


class _Marker:
    kind = ""

    def __init__(self, default=Required, *, alias=None, **constraints):
        self.default = default
        self.alias = alias
        self.constraints = constraints  # passed to pydantic.Field: ge, le, max_length, pattern...

    def __repr__(self):
        return f"{type(self).__name__}({'' if self.default is Required else repr(self.default)})"


class Query(_Marker):
    """A query string parameter: ``page: int = Query(1, ge=1)``."""
    kind = "query"


class Path(_Marker):
    """A URL path parameter, when you want to add constraints to it."""
    kind = "path"


class Header(_Marker):
    """A request header: ``user_agent: str = Header()`` reads ``User-Agent``."""
    kind = "header"


class Cookie(_Marker):
    """A cookie value."""
    kind = "cookie"


class Body(_Marker):
    """The JSON request body, for types that are not Pydantic models."""
    kind = "body"


class Form(_Marker):
    """A form field from a urlencoded or multipart body."""
    kind = "form"


class File(_Marker):
    """An uploaded file (a FileStorage) from a multipart body."""
    kind = "file"


class RequestValidationError(HTTPError):
    """The request did not match what the handler declared (status 422).

    ``errors`` is a list of ``{"type", "loc", "msg"}`` dicts. Register an
    ``@app.errorhandler(RequestValidationError)`` to change the response.
    """

    def __init__(self, errors):
        HTTPError.__init__(self, 422, "the request is not valid")
        self.errors = errors

    def get_response(self):
        return _json_response({"detail": self.errors}, 422)


class _Invalid(Exception):
    """Internal: one parameter failed; carries its error list."""

    def __init__(self, errors):
        self.errors = errors


def _missing(where, name):
    return _Invalid([{"type": "missing", "loc": [where, name], "msg": "Field required"}])


def _from_pydantic(exc, where, name=None):
    prefix = [where] if name is None else [where, name]
    return _Invalid([
        {"type": err["type"], "loc": prefix + list(err["loc"]), "msg": err["msg"]}
        for err in exc.errors(include_url=False, include_context=False, include_input=False)
    ])


# -- analysis (once per function, shared by all threads) ------------------------

class _Param:
    __slots__ = ("name", "kind", "alias", "default", "annotation", "adapter", "many", "spec",
                 "dependency", "use_cache")


class _Spec:
    __slots__ = ("params", "generator", "returns", "return_class", "status", "uses_scope")


_SCALARS = (str, int, float, bool, bytes)


def _basic_bool(text):
    low = text.strip().lower()
    if low in ("1", "true", "yes", "on", "t", "y"):
        return True
    if low in ("0", "false", "no", "off", "f", "n", ""):
        return False
    raise ValueError("not a boolean")


_BASIC = {int: int, float: float, bool: _basic_bool}


def _is_model(annotation):
    return BaseModel is not None and isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _is_body_type(annotation):
    if _is_model(annotation):
        return True
    if isinstance(annotation, type) and dataclasses.is_dataclass(annotation):
        return True
    if typing.is_typeddict(annotation) or annotation is dict:
        return True
    origin = typing.get_origin(annotation)
    if origin is dict:
        return True
    if origin in (list, tuple, set, frozenset):
        return any(_is_body_type(arg) for arg in typing.get_args(annotation))
    return False


def _is_many(annotation):
    origin = typing.get_origin(annotation)
    if origin in (list, tuple, set, frozenset) or annotation in (list, tuple, set, frozenset):
        return True
    if origin is typing.Union or origin is getattr(__import__("types"), "UnionType", None):
        return any(_is_many(arg) for arg in typing.get_args(annotation) if arg is not type(None))
    return False


def _make_adapter(annotation, marker, where):
    """A Pydantic TypeAdapter for the annotation, or None when none is needed."""
    constraints = marker.constraints if marker is not None else None
    if annotation is inspect.Parameter.empty or annotation is typing.Any:
        if not constraints:
            return None
        annotation = str
    if annotation is str and not constraints:
        return None
    if TypeAdapter is None:
        if annotation in _BASIC or annotation in _SCALARS:
            return None
        raise RuntimeError(
            f"the {where} annotation {annotation!r} needs Pydantic: pip install 'baemax[pydantic]'"
        )
    if constraints:
        annotation = typing.Annotated[annotation, pydantic.Field(**constraints)]
    return TypeAdapter(annotation)


def analyze(func, path_types, options=None, is_handler=True):
    """Describe how to call ``func``. Returns None when a plain call is enough.

    ``path_types`` maps URL parameter names to the Python type the rule's
    converter already produces (str, int, float, UUID or None).
    """
    options = options or {}
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return None
    target = inspect.unwrap(func) if callable(func) else func
    if inspect.isclass(target):
        target = target.__init__
    try:
        hints = typing.get_type_hints(target, include_extras=True)
    except Exception:
        hints = {}

    params = []
    plain = True          # stays True while a direct func(**view_args) call would do
    for parameter in signature.parameters.values():
        if parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD):
            continue
        name = parameter.name
        annotation = hints.get(name, parameter.annotation)
        default = parameter.default if parameter.default is not parameter.empty else Required
        marker = None
        if typing.get_origin(annotation) is typing.Annotated:
            arguments = typing.get_args(annotation)
            annotation = arguments[0]
            for extra in arguments[1:]:
                if isinstance(extra, (_Marker, Depends)):
                    marker = extra
        if isinstance(default, (_Marker, Depends)):
            marker, default = default, Required
        if isinstance(marker, _Marker) and marker.default is not Required and default is Required:
            default = marker.default

        item = _Param()
        item.name = name
        item.default = default
        item.annotation = annotation
        item.adapter = item.spec = item.dependency = None
        item.use_cache = True
        item.many = False
        item.alias = getattr(marker, "alias", None) or name

        if isinstance(marker, Depends):
            item.kind = "depends"
            item.dependency = marker.dependency
            item.use_cache = marker.use_cache
            item.spec = analyze(marker.dependency, {}, None, is_handler=False) or _empty_spec(marker.dependency)
            plain = False
        elif annotation is Request:
            item.kind = "request"
            plain = False
        elif marker is not None:
            item.kind = marker.kind
            plain = False
        elif name in path_types:
            item.kind = "path"
        elif annotation is FileStorage:
            item.kind = "file"
            plain = False
        elif _is_body_type(annotation):
            item.kind = "body"
            plain = False
        else:
            item.kind = "query"
            plain = False

        if item.kind == "path":
            if name not in path_types:
                raise TypeError(f"{_name(func)}: Path parameter {name!r} is not in the URL rule")
            produced = path_types[name]
            wanted = annotation
            constrained = bool(marker is not None and marker.constraints)
            if constrained or (wanted is not parameter.empty and wanted is not typing.Any
                               and wanted is not produced and wanted is not object):
                item.adapter = _make_adapter(wanted, marker, "path")
                if item.adapter is not None or wanted in _BASIC:
                    plain = False
        elif item.kind in ("query", "header", "cookie", "form"):
            if annotation is parameter.empty and default is not Required and type(default) in _BASIC:
                annotation = item.annotation = type(default)  # infer the type from the default
            item.many = item.kind in ("query", "form") and _is_many(annotation)
            item.adapter = _make_adapter(annotation, marker, item.kind)
            if item.kind == "header" and not getattr(marker, "alias", None):
                item.alias = name.replace("_", "-")
        elif item.kind == "body":
            if TypeAdapter is None:
                raise RuntimeError(f"{_name(func)}: a typed JSON body needs Pydantic: pip install 'baemax[pydantic]'")
            body_type = dict if annotation is parameter.empty else annotation
            item.adapter = TypeAdapter(body_type)
        params.append(item)

    spec = _Spec()
    spec.params = params
    spec.generator = inspect.isgeneratorfunction(inspect.unwrap(func)) if callable(func) else False
    spec.status = options.get("status_code") if is_handler else None
    spec.returns = None
    spec.return_class = None
    if is_handler:
        response_model = options.get("response_model", hints.get("return"))
        if response_model is not None and TypeAdapter is not None and _is_body_type(response_model) \
                and response_model is not dict and typing.get_origin(response_model) is not dict:
            spec.returns = TypeAdapter(response_model)
            spec.return_class = response_model if _is_model(response_model) else None
            plain = False
        if spec.status is not None:
            plain = False
        if sum(1 for p in params if p.kind == "body") > 1:
            raise TypeError(f"{_name(func)}: only one parameter can be the JSON body")
        if plain:
            return None
    spec.uses_scope = any(p.kind == "depends" for p in params)
    return spec


def _empty_spec(func):
    spec = _Spec()
    spec.params = []
    spec.generator = inspect.isgeneratorfunction(inspect.unwrap(func))
    spec.returns = spec.return_class = spec.status = None
    spec.uses_scope = False
    return spec


def _name(func):
    return getattr(func, "__qualname__", repr(func))


# -- per-thread compilation ------------------------------------------------------

class _Scope:
    """Per-request state of the dependency system."""

    __slots__ = ("cache", "exits")

    def __init__(self):
        self.cache = {}
        self.exits = None


def _run_exits(exits, exc):
    """Resume generator dependencies, newest first, so their cleanup code runs."""
    for generator in reversed(exits):
        try:
            if exc is None:
                next(generator, None)
            else:
                generator.throw(exc)
        except StopIteration:
            pass
        except BaseException as error:
            if error is not exc:
                traceback.print_exc()


def _getter(item, overrides):
    """Build the function that produces one argument: (req, view_args, scope) -> value."""
    kind = item.kind
    name = item.name
    alias = item.alias
    default = item.default
    required = default is Required
    validate = item.adapter.validator.validate_python if item.adapter is not None else None
    basic = None if validate is not None else _BASIC.get(item.annotation)

    def convert(text, where):
        if validate is not None:
            try:
                return validate(text)
            except ValidationError as exc:
                raise _from_pydantic(exc, where, alias) from None
        if basic is not None:
            try:
                return basic(text)
            except ValueError:
                raise _Invalid([{"type": "value_error", "loc": [where, alias],
                                 "msg": f"not a valid {item.annotation.__name__}"}]) from None
        return text

    if kind == "request":
        return lambda req, args, scope: req

    if kind == "path":
        if validate is None and basic is None:
            return lambda req, args, scope: args[name]
        return lambda req, args, scope: convert(args[name], "path")

    if kind == "query" or kind == "form":
        source = "args" if kind == "query" else "form"
        if item.many:
            def get(req, args, scope):
                values = getattr(req, source).getlist(alias)
                if not values:
                    if required:
                        raise _missing(kind, alias)
                    return default
                return convert(values, kind)
        else:
            lookup = dict.get

            def get(req, args, scope):
                value = lookup(getattr(req, source), alias)
                if value is None:
                    if required:
                        raise _missing(kind, alias)
                    return default
                return convert(value, kind)
        return get

    if kind == "header":
        key = alias.lower()

        def get(req, args, scope):
            value = req._hd.get(key)
            if value is None:
                if required:
                    raise _missing("header", alias)
                return default
            return convert(value, "header")
        return get

    if kind == "cookie":
        def get(req, args, scope):
            value = req.cookies.get(alias)
            if value is None:
                if required:
                    raise _missing("cookie", alias)
                return default
            return convert(value, "cookie")
        return get

    if kind == "file":
        def get(req, args, scope):
            value = req.files.get(alias)
            if value is None:
                if required:
                    raise _missing("file", alias)
                return default
            return value
        return get

    if kind == "body":
        validate_json = item.adapter.validator.validate_json

        def get(req, args, scope):
            body = req.body
            if not body:
                if required:
                    raise _missing("body", name)
                return default
            try:
                return validate_json(body)
            except ValidationError as exc:
                raise _from_pydantic(exc, "body") from None
        return get

    # kind == "depends"
    dependency = overrides.get(item.dependency, item.dependency)
    spec = item.spec
    if dependency is not item.dependency:
        spec = analyze(dependency, {}, None, is_handler=False) or _empty_spec(dependency)
    invoke = _compile(spec, replicate(dependency), overrides)
    is_generator = spec.generator
    use_cache = item.use_cache
    key = id(item.dependency)
    label = _name(dependency)

    def get(req, args, scope):
        if use_cache:
            cache = scope.cache
            if key in cache:
                return cache[key]
        value = invoke(req, args, scope)
        if is_generator:
            generator = value
            try:
                value = next(generator)
            except StopIteration:
                raise RuntimeError(f"dependency {label} did not yield a value") from None
            if scope.exits is None:
                scope.exits = [generator]
            else:
                scope.exits.append(generator)
        if use_cache:
            cache[key] = value
        return value
    return get


def _compile(spec, func, overrides):
    """Build ``invoke(req, view_args, scope) -> func(...)`` for a dependency."""
    getters = [(item.name, _getter(item, overrides)) for item in spec.params]
    if not getters:
        return lambda req, args, scope: func()

    def invoke(req, args, scope):
        kwargs = {}
        errors = None
        for name, get in getters:
            try:
                kwargs[name] = get(req, args, scope)
            except _Invalid as bad:
                errors = bad.errors if errors is None else errors + bad.errors
        if errors is not None:
            raise _Invalid(errors)
        return func(**kwargs)
    return invoke


def _finisher(spec):
    """Build the function that turns the handler's return value into a response."""
    status = spec.status
    if spec.returns is None:
        if status is None:
            return None

        def finish(rv):
            kind = type(rv)
            if kind is Response or kind is tuple:
                return rv  # the handler chose its own status
            resp = make_response(rv)
            resp.status = status
            return resp
        return finish

    to_json = spec.returns.serializer.to_json
    validate = spec.returns.validator.validate_python
    model = spec.return_class
    code = 200 if status is None else status

    def encode(value):
        if model is None or type(value) is not model:
            value = validate(value, from_attributes=True)  # dict / ORM object -> the declared model
        resp = Response.__new__(Response)
        resp.body = to_json(value)
        resp.status = code
        resp._ct = "application/json"
        return resp

    def finish(rv):
        kind = type(rv)
        if kind is Response:
            return rv
        if kind is tuple:
            return (encode(rv[0]),) + rv[1:]
        return encode(rv)
    return finish


def bind(app, rule, func):
    """Called by each thread's Dispatcher for each route. Returns a plan or None."""
    spec = app._spec_for(rule)
    if spec is None:
        return None
    overrides = app.dependency_overrides
    getters = [(item.name, _getter(item, overrides)) for item in spec.params]
    finish = _finisher(spec)
    uses_scope = spec.uses_scope

    def plan(req, args):
        kwargs = {}
        errors = None
        scope = _Scope() if uses_scope else None
        try:
            for name, get in getters:
                try:
                    kwargs[name] = get(req, args, scope)
                except _Invalid as bad:
                    errors = bad.errors if errors is None else errors + bad.errors
            if errors is not None:
                raise RequestValidationError(errors)
            rv = func(**kwargs)
        except BaseException as exc:
            if scope is not None and scope.exits:
                _run_exits(scope.exits, exc)
            raise
        if scope is not None and scope.exits:
            _run_exits(scope.exits, None)
        return rv if finish is None else finish(rv)
    return plan

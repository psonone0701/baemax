"""Typed parameters, dependency injection and Pydantic models."""

import dataclasses
import datetime
import functools
import threading
from typing import Annotated

import pytest

pydantic = pytest.importorskip("pydantic")
from pydantic import BaseModel  # noqa: E402

from baemax import (  # noqa: E402
    Baemax, Body, Cookie, Depends, File, FileStorage, Form, Header, Path, Query, Request,
    RequestValidationError, Server,
)


class Item(BaseModel):
    name: str
    price: float
    tags: list[str] = []


class PublicUser(BaseModel):
    id: int
    name: str


@pytest.fixture
def app():
    app = Baemax()
    app.testing = True
    return app


def test_plain_handlers_get_no_plan(app):
    @app.get("/a/<int:x>")
    def a(x):
        return str(x)

    @app.get("/b/<int:x>")
    def b(x: int):
        return str(x)

    @app.get("/c")
    def c(q: str = ""):
        return q

    entries = app._get_dispatcher()
    assert app._spec_for(app._by_endpoint["a"]) is None
    assert app._spec_for(app._by_endpoint["b"]) is None      # annotation matches the converter
    assert app._spec_for(app._by_endpoint["c"]) is not None  # has a query parameter
    assert entries.root is not None


def test_query_parameters(app):
    @app.get("/search")
    def search(q: str, page: int = 1, exact: bool = False, tag: list[str] = Query([]), ratio=0.5,
               when: datetime.date | None = None):
        return {"q": q, "page": page, "exact": exact, "tag": tag, "ratio": ratio,
                "when": None if when is None else when.isoformat()}

    c = app.test_client()
    assert c.get("/search?q=hi").json == {"q": "hi", "page": 1, "exact": False, "tag": [], "ratio": 0.5,
                                         "when": None}
    r = c.get("/search?q=hi&page=3&exact=true&tag=a&tag=b&ratio=2&when=2026-11-30").json
    assert r == {"q": "hi", "page": 3, "exact": True, "tag": ["a", "b"], "ratio": 2.0, "when": "2026-11-30"}


def test_validation_errors_list_every_problem(app):
    @app.get("/search")
    def search(q: str, page: int = Query(1, ge=1, le=50)):
        return "ok"

    app.testing = False
    c = app.test_client()
    r = c.get("/search?page=abc")
    assert r.status_code == 422
    errors = {tuple(e["loc"]): e["type"] for e in r.json["detail"]}
    assert errors == {("query", "q"): "missing", ("query", "page"): "int_parsing"}
    assert c.get("/search?q=x&page=99").json["detail"][0]["type"] == "less_than_equal"
    assert c.get("/search?q=x&page=50").text == "ok"


def test_path_parameter_types_from_annotations(app):
    @app.get("/orders/<order_id>")
    def order(order_id: int):
        return {"id": order_id, "type": type(order_id).__name__}

    @app.get("/small/<int:n>")
    def small(n: int = Path(le=10)):
        return {"n": n}

    app.testing = False
    c = app.test_client()
    assert c.get("/orders/15").json == {"id": 15, "type": "int"}
    r = c.get("/orders/abc")
    assert r.status_code == 422 and r.json["detail"][0]["loc"] == ["path", "order_id"]
    assert c.get("/small/7").json == {"n": 7}
    assert c.get("/small/70").status_code == 422


def test_pydantic_body_and_response_model(app):
    @app.post("/items/<int:item_id>", status_code=201)
    def create(item_id: int, item: Item, notify: bool = False) -> Item:
        assert isinstance(item, Item)
        return item.model_copy(update={"tags": item.tags + [f"id{item_id}", f"notify={notify}"]})

    @app.get("/users/<int:user_id>", response_model=PublicUser)
    def user(user_id: int):
        return {"id": user_id, "name": "asha", "password": "secret"}   # extra field is filtered out

    @app.get("/all")
    def all_users() -> list[PublicUser]:
        return [PublicUser(id=1, name="a"), {"id": "2", "name": "b"}]

    app.testing = False
    c = app.test_client()
    r = c.post("/items/7?notify=1", json={"name": "pen", "price": "2.5"})
    assert r.status_code == 201 and r.content_type == "application/json"
    assert r.json == {"name": "pen", "price": 2.5, "tags": ["id7", "notify=True"]}

    bad = c.post("/items/7", json={"name": "pen"})
    assert bad.status_code == 422 and bad.json["detail"] == [
        {"type": "missing", "loc": ["body", "price"], "msg": "Field required"}]
    assert c.post("/items/7", data="{not json", headers={"Content-Type": "application/json"}).status_code == 422
    assert c.post("/items/7").json["detail"][0] == {"type": "missing", "loc": ["body", "item"], "msg": "Field required"}

    assert c.get("/users/3").json == {"id": 3, "name": "asha"}
    assert c.get("/all").json == [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]


def test_models_and_dataclasses_can_be_returned_without_annotations(app):
    @dataclasses.dataclass
    class Point:
        x: int
        y: int

    @app.get("/model")
    def model():
        return Item(name="a", price=1)

    @app.get("/point")
    def point():
        return Point(1, 2)

    @app.get("/model-201")
    def model_201():
        return Item(name="a", price=1), 201

    c = app.test_client()
    assert c.get("/model").json == {"name": "a", "price": 1.0, "tags": []}
    assert c.get("/point").json == {"x": 1, "y": 2}
    r = c.get("/model-201")
    assert r.status_code == 201 and r.json["name"] == "a"


def test_headers_cookies_forms_files_and_request(app):
    @app.post("/everything")
    def everything(
        request: Request,
        user_agent: str = Header(),
        x_trace: Annotated[int | None, Header(alias="X-Trace-Id")] = None,
        session: str = Cookie("anon"),
        title: str = Form(),
        doc: FileStorage = File(None),
    ):
        return {"path": request.path, "ua": user_agent, "trace": x_trace, "session": session,
                "title": title, "doc": None if doc is None else doc.filename}

    boundary = "BbB"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"title\"\r\n\r\nHello\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"doc\"; filename=\"a.txt\"\r\n\r\nxyz\r\n"
            f"--{boundary}--\r\n").encode()
    c = app.test_client()
    r = c.post("/everything", data=body, cookies={"session": "s1"},
               headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": "pytest",
                        "X-Trace-Id": "77"})
    assert r.json == {"path": "/everything", "ua": "pytest", "trace": 77, "session": "s1", "title": "Hello",
                      "doc": "a.txt"}


def test_body_marker_for_plain_types(app):
    @app.post("/numbers")
    def numbers(values: list[int] = Body()):
        return {"sum": sum(values)}

    app.testing = False
    c = app.test_client()
    assert c.post("/numbers", json=[1, 2, 3]).json == {"sum": 6}
    assert c.post("/numbers", json=[1, "x"]).status_code == 422


def test_dependencies_nested_cached_and_cleaned_up(app):
    log = []

    def settings():
        log.append("settings")
        return {"limit": 10}

    def get_db(conf=Depends(settings)):
        log.append("db-open")
        try:
            yield {"conf": conf, "open": True}
        finally:
            log.append("db-close")

    def current_user(db=Depends(get_db), token: str = Header(alias="Authorization")):
        return {"token": token, "db_open": db["open"]}

    class Pagination:
        def __init__(self, page: int = 1, size: int = 20):
            self.page, self.size = page, size

    @app.get("/me")
    def me(user=Depends(current_user), db=Depends(get_db), conf=Depends(settings),
           paging: Pagination = Depends(Pagination)):
        log.append("handler")
        return {"user": user, "same_db": db["conf"] is conf, "limit": conf["limit"],
                "page": paging.page, "size": paging.size}

    c = app.test_client()
    r = c.get("/me?page=4", headers={"Authorization": "t0k"})
    assert r.json == {"user": {"token": "t0k", "db_open": True}, "same_db": True, "limit": 10, "page": 4, "size": 20}
    assert log == ["settings", "db-open", "handler", "db-close"]   # each dependency ran once

    app.testing = False
    r = c.get("/me")
    assert r.status_code == 422 and r.json["detail"][0]["loc"] == ["header", "Authorization"]


def test_dependency_cleanup_runs_when_the_handler_fails(app):
    log = []

    def resource():
        try:
            yield "r"
        except ValueError:
            log.append("rolled back")
            raise
        finally:
            log.append("closed")

    @app.get("/fail")
    def fail(r=Depends(resource)):
        raise ValueError("nope")

    @app.errorhandler(ValueError)
    def on_value_error(exc):
        return {"error": str(exc)}, 400

    r = app.test_client().get("/fail")
    assert r.status_code == 400 and r.json == {"error": "nope"}
    assert log == ["rolled back", "closed"]


def test_dependency_overrides(app):
    def get_db():
        return "real"

    @app.get("/db")
    def db(value=Depends(get_db)):
        return value

    c = app.test_client()
    assert c.get("/db").text == "real"
    app.dependency_overrides[get_db] = lambda: "fake"
    assert c.get("/db").text == "fake"
    app.dependency_overrides.clear()
    assert c.get("/db").text == "real"


def test_decorators_with_wraps_keep_injection(app):
    def logged(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            return {"wrapped": func(*args, **kwargs)}
        return wrapper

    @app.get("/w/<int:n>")
    @logged
    def w(n: int, times: int = 2):
        return n * times

    assert app.test_client().get("/w/4?times=5").json == {"wrapped": 20}


def test_custom_validation_error_handler(app):
    @app.errorhandler(RequestValidationError)
    def invalid(exc):
        return {"problems": len(exc.errors)}, 400

    @app.get("/n")
    def n(a: int, b: int):
        return "ok"

    r = app.test_client().get("/n?a=x")
    assert r.status_code == 400 and r.json == {"problems": 2}


def test_two_body_parameters_are_refused(app):
    @app.post("/two")
    def two(a: Item, b: Item):
        return "x"

    with pytest.raises(TypeError):
        app.test_client().post("/two", json={})


def test_injection_over_a_real_server_from_many_threads(app):
    seen = set()

    def worker_id():
        return threading.get_ident()

    @app.post("/sum/<int:base>")
    def total(base: int, item: Item, factor: int = 1, thread=Depends(worker_id)) -> Item:
        seen.add(thread)
        return Item(name=item.name, price=(item.price + base) * factor)

    import http.client
    import json

    srv = Server(app, "127.0.0.1", 0, quiet=True, threads=4)
    srv.start()
    errors = []
    try:
        def client(n):
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
                for i in range(40):
                    conn.request("POST", f"/sum/{n}?factor=2", body=json.dumps({"name": "x", "price": i}),
                                 headers={"Content-Type": "application/json"})
                    data = json.loads(conn.getresponse().read())
                    assert data == {"name": "x", "price": (i + n) * 2.0, "tags": []}, data
                conn.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        threads = [threading.Thread(target=client, args=(n,)) for n in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
    finally:
        srv.stop()
    assert not errors, errors[:3]
    assert len(seen) > 1

"""Static files, templates, gather/spawn and the free-threading helpers."""

import os
import threading
import time

import pytest

from baemax import Baemax, gather, render_template_string, request, send_file, shared, spawn
from baemax._ft import own_int, replicate


def test_static_files_and_traversal(tmp_path):
    root = tmp_path / "site"
    (root / "static" / "css").mkdir(parents=True)
    (root / "static" / "css" / "app.css").write_text("body{}")
    (root / "secret.txt").write_text("secret")
    app = Baemax(static_folder="static")
    app.root_path = str(root)
    app.static_folder = str(root / "static")
    c = app.test_client()
    r = c.get("/static/css/app.css")
    assert r.status_code == 200 and r.text == "body{}" and r.content_type.startswith("text/css")
    assert r.headers["ETag"] and r.headers["Last-Modified"]
    assert c.get("/static/css/app.css", headers={"If-None-Match": r.headers["ETag"]}).status_code == 304
    assert c.get("/static/missing.css").status_code == 404
    for attack in ("/static/../secret.txt", "/static/%2e%2e/secret.txt", "/static/css/../../secret.txt",
                   "/static//etc/passwd"):
        assert c.get(attack).status_code == 404, attack


def test_send_file_large_and_attachment(tmp_path):
    path = tmp_path / "data.bin"
    path.write_bytes(os.urandom(700_000))
    app = Baemax()

    @app.get("/dl")
    def dl():
        return send_file(str(path), as_attachment=True, download_name="report.bin")

    r = app.test_client().get("/dl")
    assert r.body == path.read_bytes()
    assert r.headers["Content-Disposition"] == 'attachment; filename="report.bin"'
    assert r.headers["Content-Length"] == "700000"


def test_templates():
    pytest.importorskip("jinja2")
    app = Baemax()

    @app.get("/hi/<name>")
    def hi(name):
        return render_template_string("<p>Hello {{ name }} from {{ request.path }}</p>", name=name)

    # autoescaping applies to every value, including request.path
    assert app.test_client().get("/hi/<b>").text == "<p>Hello &lt;b&gt; from /hi/&lt;b&gt;</p>"


def test_gather_runs_at_the_same_time_and_keeps_order():
    app = Baemax()

    def slow(value):
        time.sleep(0.2)
        return value, request.path, threading.get_ident()

    @app.get("/fan")
    def fan():
        started = time.perf_counter()
        results = gather(lambda: slow("a"), lambda: slow("b"), lambda: slow("c"))
        return {"values": [r[0] for r in results], "paths": [r[1] for r in results],
                "threads": len({r[2] for r in results}), "took": time.perf_counter() - started}

    data = app.test_client().get("/fan").json
    assert data["values"] == ["a", "b", "c"]
    assert data["paths"] == ["/fan"] * 3          # request is visible inside the helpers
    assert data["threads"] == 3 and data["took"] < 0.45


def test_gather_raises_the_error_and_spawn_returns_a_future():
    def bad():
        raise ValueError("nope")

    with pytest.raises(ValueError):
        gather(lambda: 1, bad)
    assert spawn(lambda x: x * 2, 21).result(5) == 42
    assert gather() == []


def test_replicate_keeps_behaviour():
    state = {"n": 0}

    def make(step):
        def handler(value, extra=1, *, key="k"):
            """doc"""
            state["n"] += step
            return value + extra, key
        handler.tag = "t"
        return handler

    original = make(2)
    copy = replicate(original)
    assert copy is not original and copy.__name__ == "handler" and copy.__doc__ == "doc"
    assert copy(1) == (2, "k") and original(1, 2, key="z") == (3, "z")
    assert state["n"] == 4  # both use the same closure state

    class Views:
        def show(self):
            return "shown"

    bound = replicate(Views().show)
    assert bound() == "shown"
    assert replicate(len) is len


def test_shared_and_own_int_are_harmless():
    box = shared({"a": 1})
    assert box == {"a": 1}
    assert shared("text") == "text" and shared(5) == 5
    assert own_int(70000) == 70000

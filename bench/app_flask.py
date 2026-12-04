"""Benchmark app, Flask version. Same routes as bench/app_baemax.py."""
import time

from flask import Flask, request

app = Flask(__name__)


@app.get("/")
def index():
    return "Hello, World!"


@app.get("/json")
def json_view():
    return {"message": "Hello, World!", "n": 1, "items": [1, 2, 3]}


@app.get("/users/<int:user_id>")
def user(user_id):
    return {"id": user_id, "name": "user", "q": request.args.get("q")}


@app.post("/echo")
def echo():
    return request.get_json()


@app.get("/cpu")
def cpu():
    total = 0
    for i in range(20_000):
        total += i * i % 7
    return {"total": total}


@app.get("/sleep")
def sleep():
    time.sleep(0.05)
    return {"slept": 0.05}


from pydantic import BaseModel  # noqa: E402


class Item(BaseModel):
    name: str
    price: float
    tags: list[str] = []


@app.post("/items/<int:item_id>")
def create_item(item_id):
    item = Item.model_validate_json(request.get_data())
    notify = request.args.get("notify", "false") == "true"  # noqa: F841
    return app.response_class(item.model_dump_json(), status=201, mimetype="application/json")

"""Benchmark app, FastAPI version. Same routes as bench/app_baemax.py.

/cpu and /sleep are written the way each framework wants them: async with
asyncio.sleep for the wait, and a plain def (run in FastAPI's thread pool) for
the CPU work.
"""
import asyncio
from typing import Any

from fastapi import Body, FastAPI
from fastapi.responses import PlainTextResponse

app = FastAPI()


@app.get("/", response_class=PlainTextResponse)
async def index():
    return "Hello, World!"


@app.get("/json")
async def json_view():
    return {"message": "Hello, World!", "n": 1, "items": [1, 2, 3]}


@app.get("/users/{user_id}")
async def user(user_id: int, q: str | None = None):
    return {"id": user_id, "name": "user", "q": q}


@app.post("/echo")
async def echo(payload: Any = Body(...)):
    return payload


@app.get("/cpu")
def cpu():
    total = 0
    for i in range(20_000):
        total += i * i % 7
    return {"total": total}


@app.get("/sleep")
async def sleep():
    await asyncio.sleep(0.05)
    return {"slept": 0.05}


from fastapi import Depends  # noqa: E402
from pydantic import BaseModel  # noqa: E402


class Item(BaseModel):
    name: str
    price: float
    tags: list[str] = []


def get_settings():
    return {"currency": "INR"}


@app.post("/items/{item_id}", status_code=201)
async def create_item(item_id: int, item: Item, notify: bool = False, settings=Depends(get_settings)) -> Item:
    return item

"""A typical API call, FastAPI version. Same routes as bench/app_real_baemax.py.

Two apps:
  app       async handlers with `await asyncio.sleep` (an async database driver)
  app_sync  plain `def` handlers with `time.sleep` (a normal blocking driver;
            FastAPI runs these in its thread pool)
"""
import asyncio
import time

from fastapi import Depends, FastAPI, Query
from pydantic import BaseModel

DB_WAIT = 0.005


class Order(BaseModel):
    id: int
    user_id: int
    item: str
    quantity: int
    price: float
    status: str


class OrderIn(BaseModel):
    user_id: int
    item: str
    quantity: int = 1
    price: float


def rows(user_id, limit):
    return [
        {"id": n, "user_id": user_id, "item": f"item-{n}", "quantity": n % 5 + 1,
         "price": 9.99 + n, "status": "shipped" if n % 2 else "pending"}
        for n in range(limit)
    ]


# -- async version -------------------------------------------------------------

app = FastAPI()


async def get_db():
    yield "connection"


@app.get("/orders/{user_id}")
async def list_orders(user_id: int, limit: int = Query(20, ge=1, le=100), db=Depends(get_db)) -> list[Order]:
    await asyncio.sleep(DB_WAIT)
    return rows(user_id, limit)


@app.post("/orders", status_code=201)
async def create_order(order: OrderIn, db=Depends(get_db)) -> Order:
    await asyncio.sleep(DB_WAIT)
    return Order(id=1, status="pending", **order.model_dump())


# -- sync version --------------------------------------------------------------

app_sync = FastAPI()


def get_db_sync():
    yield "connection"


@app_sync.get("/orders/{user_id}")
def list_orders_sync(user_id: int, limit: int = Query(20, ge=1, le=100), db=Depends(get_db_sync)) -> list[Order]:
    time.sleep(DB_WAIT)
    return rows(user_id, limit)


@app_sync.post("/orders", status_code=201)
def create_order_sync(order: OrderIn, db=Depends(get_db_sync)) -> Order:
    time.sleep(DB_WAIT)
    return Order(id=1, status="pending", **order.model_dump())

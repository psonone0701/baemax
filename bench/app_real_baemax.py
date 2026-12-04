"""A typical API call, baemax version. Same routes as bench/app_real_fastapi.py.

GET /orders/<user_id>?limit=20
    check the query parameter, wait 5 ms for the "database" (a sleep stands in
    for a query over the network), build the rows, return them through a
    Pydantic response model (about 1.6 KB of JSON).

POST /orders
    validate a JSON body with Pydantic, wait 5 ms for the "insert", return the
    stored order.
"""
import sys
import time

from pydantic import BaseModel

from baemax import Baemax, Depends, Query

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


def get_db():
    yield "connection"  # stands for taking a connection from a pool and giving it back


app = Baemax()


@app.get("/orders/<int:user_id>")
def list_orders(user_id: int, limit: int = Query(20, ge=1, le=100), db=Depends(get_db)) -> list[Order]:
    time.sleep(DB_WAIT)
    return [
        {"id": n, "user_id": user_id, "item": f"item-{n}", "quantity": n % 5 + 1,
         "price": 9.99 + n, "status": "shipped" if n % 2 else "pending"}
        for n in range(limit)
    ]


@app.post("/orders", status_code=201)
def create_order(order: OrderIn, db=Depends(get_db)) -> Order:
    time.sleep(DB_WAIT)
    return Order(id=1, status="pending", **order.model_dump())


if __name__ == "__main__":
    app.run(port=int(sys.argv[1]), quiet=True, keepalive_timeout=120)

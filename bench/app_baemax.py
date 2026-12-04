"""Benchmark app. Same routes as bench/app_flask.py."""
import time

from baemax import Baemax, request

app = Baemax()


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


try:
    from pydantic import BaseModel

    from baemax import Depends

    class Item(BaseModel):
        name: str
        price: float
        tags: list[str] = []

    def get_settings():
        return {"currency": "INR"}

    @app.post("/items/<int:item_id>", status_code=201)
    def create_item(item_id: int, item: Item, notify: bool = False, settings=Depends(get_settings)) -> Item:
        return item
except ImportError:
    pass


if __name__ == "__main__":
    import sys
    threads = int(sys.argv[2]) if len(sys.argv) > 2 else None
    app.run(port=int(sys.argv[1]) if len(sys.argv) > 1 else 8000, threads=threads)

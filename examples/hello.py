"""Smallest baemax app.  Run:  python3.14t examples/hello.py"""

import time

from baemax import Baemax, abort, request

app = Baemax(__name__)

USERS = {1: {"id": 1, "name": "Asha"}, 2: {"id": 2, "name": "Ravi"}}


@app.get("/")
def index():
    return "Hello from baemax\n"


@app.get("/users/<int:user_id>")
def get_user(user_id):
    user = USERS.get(user_id)
    if user is None:
        abort(404, "no such user")
    return user  # a dict is sent as JSON


@app.post("/users")
def create_user():
    data = request.get_json()
    user = {"id": max(USERS) + 1, "name": data["name"]}
    USERS[user["id"]] = user
    return user, 201


@app.get("/slow")
def slow():
    time.sleep(0.1)  # blocking is fine: other requests run on other threads
    return {"slept": 0.1}


@app.get("/cpu")
def cpu():
    total = 0
    for i in range(200_000):  # pure Python work: runs in parallel on python3.14t
        total += i * i % 7
    return {"total": total}


if __name__ == "__main__":
    app.run(port=8000)

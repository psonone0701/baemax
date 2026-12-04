"""Open N keep-alive connections, use each once, then leave them idle.

    python bench/idle_conns.py 10000 8765

Prints "ready <count>" when all are open and stays alive until it is killed.
It stands for the many clients that are connected to an API but not sending
anything at this moment.
"""
import resource
import socket
import sys
import time

count, port = int(sys.argv[1]), int(sys.argv[2])
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))

request = b"GET /orders/1?limit=1 HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
socks = []
for _ in range(count):
    sock = socket.create_connection(("127.0.0.1", port))
    socks.append(sock)
# One real request per connection, so these are proven HTTP keep-alive connections.
for start in range(0, count, 200):
    batch = socks[start:start + 200]
    for sock in batch:
        sock.sendall(request)
    for sock in batch:
        data = b""
        while b"\r\n\r\n" not in data or not data.rstrip().endswith(b"]"):
            chunk = sock.recv(65536)
            if not chunk:
                raise SystemExit("the server closed a connection")
            data += chunk
print(f"ready {len(socks)}", flush=True)
while True:
    time.sleep(3600)

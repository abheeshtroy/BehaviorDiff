"""Smallest MySQL-backed HTTP app for the MySQL integration test.

POST /orders stores an order and answers with its id. ORDER_STATUS is the line
the integration test rewrites on the target ref, so the two versions answer
identically over HTTP and differ only in the row they write.
"""

import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

import pymysql

ORDER_STATUS = "confirmed"


def connect() -> pymysql.connections.Connection:
    return pymysql.connect(
        host=os.environ["MYSQL_HOST"],
        port=int(os.environ["MYSQL_PORT"]),
        user=os.environ["MYSQL_USER"],
        password=os.environ["MYSQL_PASSWORD"],
        database=os.environ["MYSQL_DATABASE"],
        autocommit=True,
    )


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path != "/orders":
            self._send(404, {"error": "not found"})
            return
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        with connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO orders (item, status) VALUES (%s, %s)", (body["item"], ORDER_STATUS))
            order_id = cur.lastrowid
        self._send(201, {"id": order_id})

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8000), Handler).serve_forever()

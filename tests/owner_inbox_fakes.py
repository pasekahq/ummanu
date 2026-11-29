"""A fake C1 owner inbox on a unix socket, and the inbox relay it answers, for the relay and publisher tests."""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
from collections.abc import Callable
from pathlib import Path

RELAY = Path(__file__).resolve().parents[1] / "packaging" / "owner-inbox-relay" / "ummanu-inbox-relay"

Answer = Callable[[bytes], tuple[int, bytes]]


class FakeInbox:
    """An HTTP/1.1 server on a unix socket that records each request body and answers with `answer(body)`."""

    def __init__(self, path: str, answer: Answer) -> None:
        self.bodies: list[bytes] = []
        self.release = threading.Event()
        inbox = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                inbox.bodies.append(body)
                status, raw = answer(body)
                if status == 0:
                    inbox.release.wait(10)
                    return
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: object) -> None:
                pass

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.server = Server(path, Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class StoreAnswer:
    """The inbox's publish rule: a new id is stored, the same content again is harmless, other content conflicts."""

    def __init__(self) -> None:
        self.stored: dict[str, bytes] = {}

    def __call__(self, body: bytes) -> tuple[int, bytes]:
        packet = json.loads(body)["packet"]
        held = self.stored.setdefault(packet["id"], body)
        if held != body:
            return 409, json.dumps({"code": "conflict", "message": "id holds other content"}).encode()
        return 200, json.dumps({"id": packet["id"]}).encode()

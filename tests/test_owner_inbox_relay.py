"""The owner inbox relay run as its forced command would run it, against a fake C1 inbox on a unix socket."""

from __future__ import annotations

import http.server
import json
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path

RELAY = Path(__file__).resolve().parents[1] / "packaging" / "owner-inbox-relay" / "ummanu-inbox-relay"

VECTOR_KEY = bytes(range(32))
VECTOR_EVENT = {
    "kind": "task_result",
    "id": "relay-test:vector-1",
    "payload": 'Готово: test vector ✓ "quoted"\nline two',
    "source_ts": 1700000000.5,
}
# Computed once with ulei's reference producer (`Paseka.packet`, then `canonical({"packet": ...})`).
VECTOR_BODY = (
    '{"packet":{"id":"relay-test:vector-1","kind":"task_result",'
    '"mac":"483ef8ccf4db6b9011f23efbec64c2fbcf630d4580de471677680be31e19698f",'
    '"payload":"Готово: test vector ✓ \\"quoted\\"\\nline two","source_ts":1700000000.5,'
    '"trust":"untrusted-source-data","version":1}}'
).encode()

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


def json_answer(status: int, value: object) -> Answer:
    return lambda body: (status, json.dumps(value).encode())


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


class RelayTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="inbox-relay-"))
        self.addCleanup(shutil.rmtree, self.dir)
        self.socket = str(self.dir / "inbox.sock")
        self.key_file = self.write_key(VECTOR_KEY)

    def write_key(self, key: bytes, mode: int = 0o600, name: str = "producer.key") -> Path:
        path = self.dir / name
        path.write_bytes(key)
        path.chmod(mode)
        return path

    def inbox(self, answer: Answer) -> FakeInbox:
        fake = FakeInbox(self.socket, answer)
        self.addCleanup(fake.close)
        return fake

    def relay(self, event: object, *extra: str, key_file: Path | None = None) -> tuple[int, dict]:
        stdin = event if isinstance(event, bytes) else json.dumps(event, ensure_ascii=False).encode()
        argv = ["--socket", self.socket, "--key-file", str(key_file or self.key_file), *extra]
        done = subprocess.run(
            [sys.executable, "-I", str(RELAY), *argv],
            input=stdin,
            capture_output=True,
            timeout=30,
            check=False,
        )
        lines = done.stdout.decode().splitlines()
        self.assertEqual(len(lines), 1, done.stdout + done.stderr)
        return done.returncode, json.loads(lines[0])


class PacketTests(RelayTestCase):
    def test_sends_the_reference_producers_packet_byte_for_byte(self) -> None:
        fake = self.inbox(StoreAnswer())
        code, line = self.relay(VECTOR_EVENT)
        self.assertEqual((code, line), (0, {"status": "published", "id": "relay-test:vector-1"}))
        self.assertEqual(fake.bodies, [VECTOR_BODY])

    def test_accepts_an_id_and_a_payload_at_their_c1_limits(self) -> None:
        self.inbox(StoreAnswer())
        event = {"kind": "weekly", "id": "a" * 96, "payload": "é" * 32768, "source_ts": 0}
        self.assertEqual(self.relay(event)[0], 0)


def event_bytes(**changes: object) -> bytes:
    return json.dumps({**VECTOR_EVENT, **changes}).encode()


class InvalidInputTests(RelayTestCase):
    """Each case runs with an absent key file and no inbox: an `invalid` answer proves neither was touched."""

    def assert_invalid(self, cases: dict[bytes, str]) -> None:
        for stdin, reason in cases.items():
            with self.subTest(stdin=stdin[:80]):
                code, line = self.relay(stdin, key_file=self.dir / "absent.key")
                self.assertEqual((code, line["status"]), (65, "invalid"), line)
                self.assertIn(reason, line["reason"])

    def test_refuses_input_that_is_not_one_object_of_the_four_fields(self) -> None:
        self.assert_invalid(
            {
                b"not json": "not one JSON value",
                b"\xff{}": "not UTF-8",
                b"[]": "not a JSON object",
                event_bytes() + event_bytes(): "not one JSON value",
                json.dumps({"kind": "weekly", "id": "a", "payload": "x"}).encode(): "missing ['source_ts']",
                event_bytes(trust="untrusted-source-data"): "unexpected ['trust']",
                b'{"kind":"weekly","kind":"weekly","id":"a","payload":"x","source_ts":1}': "repeats a field",
                b'{"kind":"weekly","id":"a","payload":"x","source_ts":NaN}': "NaN",
            }
        )

    def test_refuses_a_kind_id_or_payload_outside_c1(self) -> None:
        self.assert_invalid(
            {
                event_bytes(kind="owner_note"): "kind",
                event_bytes(kind=7): "kind",
                event_bytes(id="has space"): "id",
                event_bytes(id="a" * 97): "id",
                event_bytes(id="a\n"): "id",
                event_bytes(payload=" \n\t"): "payload",
                event_bytes(payload="x" * 65537): "payload exceeds 65536",
                event_bytes(payload="\ud800"): "payload is not valid Unicode",
            }
        )

    def test_refuses_a_source_ts_outside_c1(self) -> None:
        self.assert_invalid(
            {
                event_bytes(source_ts="1700000000"): "source_ts",
                event_bytes(source_ts=True): "source_ts",
                event_bytes(source_ts=-1): "source_ts is negative",
                event_bytes(source_ts=time.time() + 3600): "future",
            }
        )


class KeyFileTests(RelayTestCase):
    def test_refuses_a_key_file_producer_key_would_refuse_without_calling_the_inbox(self) -> None:
        fake = self.inbox(StoreAnswer())
        cases = {
            self.write_key(VECTOR_KEY, mode=0o640, name="group.key"): "open to group or others",
            self.write_key(VECTOR_KEY, mode=0o604, name="other.key"): "open to group or others",
            self.write_key(VECTOR_KEY[:31], name="short.key"): "got 31",
            self.write_key(VECTOR_KEY + b"\n", name="long.key"): "got 33",
            self.dir / "absent.key": "No such file",
        }
        for key_file, reason in cases.items():
            with self.subTest(key_file=key_file.name):
                code, line = self.relay(VECTOR_EVENT, key_file=key_file)
                self.assertEqual((code, line["status"]), (78, "config"), line)
                self.assertIn(reason, line["reason"])
        self.assertEqual(fake.bodies, [])


class AnswerTests(RelayTestCase):
    def test_repeating_a_published_event_is_published_again(self) -> None:
        fake = self.inbox(StoreAnswer())
        first = self.relay(VECTOR_EVENT)
        second = self.relay(VECTOR_EVENT)
        self.assertEqual(first, (0, {"status": "published", "id": "relay-test:vector-1"}))
        self.assertEqual(second, first)
        self.assertEqual(fake.bodies, [VECTOR_BODY, VECTOR_BODY])

    def test_other_content_under_a_published_id_is_a_conflict(self) -> None:
        self.inbox(StoreAnswer())
        self.relay(VECTOR_EVENT)
        code, line = self.relay({**VECTOR_EVENT, "payload": "other text"})
        self.assertEqual(
            (code, line),
            (3, {"status": "conflict", "id": "relay-test:vector-1", "message": "id holds other content"}),
        )

    def test_any_other_c1_error_is_refused_with_its_code_and_message(self) -> None:
        self.inbox(json_answer(401, {"code": "unauthenticated", "message": "mac does not match"}))
        code, line = self.relay(VECTOR_EVENT)
        self.assertEqual(
            (code, line),
            (4, {"status": "refused", "code": "unauthenticated", "message": "mac does not match"}),
        )

    def assert_unavailable_answers(self, answers: dict[str, Answer]) -> None:
        current: list[Answer] = []
        self.inbox(lambda body: current[-1](body))
        for name, answer in answers.items():
            with self.subTest(answer=name):
                current.append(answer)
                code, line = self.relay(VECTOR_EVENT)
                self.assertEqual((code, line["status"]), (75, "unavailable"), line)
                self.assertIn("answer", line["reason"])

    def test_a_success_answer_other_than_the_events_publish_response_is_unavailable(self) -> None:
        self.assert_unavailable_answers(
            {
                "another id": json_answer(200, {"id": "relay-test:other"}),
                "extra field": json_answer(200, {"id": "relay-test:vector-1", "stored": True}),
                "not json": lambda body: (200, b"stored"),
                "json array": json_answer(200, ["relay-test:vector-1"]),
            }
        )

    def test_an_error_answer_that_is_not_a_c1_error_is_unavailable(self) -> None:
        self.assert_unavailable_answers(
            {
                "error without code": json_answer(500, {"error": "boom"}),
                "unknown error code": json_answer(400, {"code": "teapot", "message": "no"}),
                "error with extra field": json_answer(409, {"code": "conflict", "message": "m", "id": "x"}),
            }
        )


class UnavailableTests(RelayTestCase):
    def assert_unavailable(self, *extra: str) -> str:
        code, line = self.relay(VECTOR_EVENT, *extra)
        self.assertEqual((code, line["status"]), (75, "unavailable"), line)
        return line["reason"]

    def test_a_missing_socket_is_unavailable(self) -> None:
        self.assertIn("No such file", self.assert_unavailable())

    def test_a_socket_nobody_listens_on_is_unavailable(self) -> None:
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(self.socket)
        dead.close()
        self.assertIn("refused", self.assert_unavailable())

    def test_an_inbox_that_does_not_answer_in_time_is_unavailable(self) -> None:
        fake = self.inbox(lambda body: (0, b""))
        self.assertIn("no answer within 0.3 s", self.assert_unavailable("--timeout", "0.3"))
        self.assertEqual(fake.bodies, [VECTOR_BODY])


if __name__ == "__main__":
    unittest.main()

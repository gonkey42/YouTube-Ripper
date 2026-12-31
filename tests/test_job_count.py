"""Check over real connections that a job stops counting however its response ends."""

import json
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from werkzeug.serving import WSGIRequestHandler, make_server

import app as webapp
import jobs


class QuietHandler(WSGIRequestHandler):
    def log(self, *args):
        pass


class JobCountTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        (Path(temp.name) / "a.txt").write_text("hello", encoding="utf-8")
        self.counts = []

        def process(*args):
            self.counts.append(jobs._count)
            for _ in range(50):
                yield ("status", "working")
                time.sleep(0.02)
            yield ("result", {})

        for patcher in (
            patch.object(jobs, "_count", 0), patch.object(jobs, "_closed", False),
            patch.object(webapp.ripper, "OUTPUT_DIR", Path(temp.name)),
            patch.object(webapp.ripper, "process", process),
            patch.object(webapp, "dependency_issues", return_value=[]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = make_server("127.0.0.1", 0, webapp.app, threaded=True, request_handler=QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def connect(self, method, path, body="", headers=""):
        client = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=10)
        self.addCleanup(client.close)
        client.sendall((
            f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
            f"{headers}Content-Length: {len(body)}\r\n\r\n{body}"
        ).encode())
        return client

    def rip(self):
        return self.connect("POST", "/rip", json.dumps({"url": "https://youtu.be/abc", "mode": "audio"}))

    def read_all(self, client):
        received = b""
        while chunk := client.recv(65536):
            received += chunk
        return received

    def assert_count_returns_to_zero(self):
        deadline = time.monotonic() + 5
        while jobs._count and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(jobs._count, 0)

    def test_finished_job(self):
        self.assertIn(b'"result"', self.read_all(self.rip()))
        self.assertEqual(self.counts, [1])
        self.assert_count_returns_to_zero()

    def test_client_leaves_early(self):
        for reset in (False, True):
            with self.subTest(reset=reset):
                client = self.rip()
                while b"working" not in client.recv(4096):
                    pass
                self.assertEqual(jobs._count, 1)
                if reset:
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                client.close()
                self.assert_count_returns_to_zero()

    def test_file_download(self):
        for method, headers, status, body in (
            ("GET", "", b" 200 ", b"hello"),
            ("GET", "Range: bytes=1-2\r\n", b" 206 ", b"el"),
            ("HEAD", "", b" 200 ", b""),
        ):
            with self.subTest(method=method, headers=headers):
                head, _, received = self.read_all(self.connect(method, "/files/a.txt", headers=headers)).partition(b"\r\n\r\n")
                self.assertIn(status, head)
                self.assertEqual(received, body)
                self.assert_count_returns_to_zero()


if __name__ == "__main__":
    unittest.main()

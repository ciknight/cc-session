import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import monitor
from claude_sessions import config


class ReloadHTTPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cfg = patch.object(config, "CLAUDE_DIR", self.root)
        cfg.start()
        self.addCleanup(cfg.stop)
        (self.root / "projects").mkdir()
        self.mon = monitor.Monitor(600)
        self.mon.scan_thread = threading.current_thread()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          monitor.make_handler(self.mon, 3))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def post(self, body=b"{}", headers=None):
        if headers is None:
            headers = {"Content-Type": "application/json"}
        req = Request(self.base + "/sessions/reload", data=body,
                      headers=headers, method="POST")
        return urlopen(req)

    def test_reload_is_queued(self):
        with self.post() as response:
            self.assertEqual(response.status, 202)
            self.assertEqual(json.load(response), {"queued": True, "pending": False})
        self.assertTrue(self.mon.reload_pending)
        self.assertTrue(self.mon.maintenance_wakeup.is_set())

    def test_reload_requires_json_and_same_origin(self):
        for headers, code in (({}, 415),
                              ({"Content-Type": "application/json",
                                "Origin": "http://evil.invalid"}, 403)):
            with self.subTest(headers=headers):
                with self.assertRaises(HTTPError) as error:
                    self.post(headers=headers)
                self.assertEqual(error.exception.code, code)

    def test_reload_unavailable(self):
        self.mon.scan_thread = None
        with self.assertRaises(HTTPError) as error:
            self.post()
        self.assertEqual(error.exception.code, 503)
        self.mon.scan_thread = threading.current_thread()
        (self.root / "projects").rmdir()
        with self.assertRaises(HTTPError) as error:
            self.post()
        self.assertEqual(error.exception.code, 503)
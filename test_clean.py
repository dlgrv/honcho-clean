import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class Test(unittest.TestCase):
    def test_manual(self):
        path = Path("SKILL.md")
        self.assertTrue(path.exists())
        meta = path.read_text().split("---")[1].splitlines()
        self.assertIn("disable-model-invocation: true", meta)
        self.assertIn("user-invocable: true", meta)
        self.assertIn("DELETE <code>", path.read_text())

    def test_flow(self):
        self.assertTrue(Path("clean.py").exists())
        rows = [
            {
                "id": f"x{i}",
                "observed_id": "u",
                "observer_id": "dsh",
                "content": "same",
                "level": 1,
                "session_id": "s",
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
            }
            for i in range(51)
        ]

        class API(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if self.headers.get("Authorization") != "Bearer fixture-key":
                    return self.send_error(401)
                if json.loads(self.rfile.read(int(self.headers["Content-Length"]))) != {
                    "filters": {"observed_id": "u"}
                }:
                    return self.send_error(400)
                page = int(self.path.split("page=")[1].split("&")[0])
                start = (page - 1) * 50
                self.send_response(200)
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "total": len(rows),
                            "pages": (len(rows) + 49) // 50,
                            "items": rows[start : start + 50],
                        }
                    ).encode()
                )

            def do_DELETE(self):
                if self.path != "/v3/workspaces/w/conclusions/x50":
                    return self.send_error(400)
                rows.pop()
                self.send_response(204)
                self.end_headers()

        with (
            tempfile.TemporaryDirectory() as home,
            HTTPServer(("127.0.0.1", 0), API) as server,
        ):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            cfg = Path(home) / ".honcho"
            cfg.mkdir()
            (cfg / "config.json").write_text(
                json.dumps(
                    {
                        "baseUrl": f"http://127.0.0.1:{server.server_port}",
                        "hosts": {"dsh": {"workspace": "w"}},
                        "peerName": "u",
                        "apiKey": "${HONCHO_API_KEY}",
                    }
                )
            )

            def run(*args, ok=True):
                r = subprocess.run(
                    [sys.executable, "clean.py", *args],
                    env=dict(os.environ, HOME=home, HONCHO_API_KEY="fixture-key"),
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r.returncode == 0, ok, r.stderr)
                if not ok:
                    return r.stderr
                return json.loads(r.stdout)

            self.assertEqual(run("audit", "50")["items"][0]["id"], "x50")
            self.assertEqual(run("sample"), {"sampled": 50, "exact_repeats": 49})
            run("plan", "unknown", ok=False)
            token = run("plan", "x50")["code"]
            self.assertIn("Invalid code", run("apply", "bad", "x50", ok=False))
            rows[-1]["content"] = "changed"
            run("apply", token, "x50", ok=False)
            rows[-1]["observed_id"] = "other"
            run("audit", ok=False)
            self.assertEqual(len(rows), 51)
            rows[-1]["observed_id"] = "u"
            token = run("plan", "x50")["code"]
            self.assertEqual(run("apply", token, "x50")["after"], 50)
            self.assertEqual(len(rows), 50)
            backup = next(iter(cfg.rglob("backup-*.json")))
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

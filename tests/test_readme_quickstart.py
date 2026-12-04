import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest


@pytest.mark.parametrize(("flag_key", "targeting_key", "value", "variant"), [
    ("first/flag", "first-subject", True, "enabled"),
    ("second.flag", "second-subject", False, "baseline"),
])
def test_dataway_quickstart_reads_remote_flag_and_flushes_all_signals(flag_key, targeting_key, value, variant):
    root = Path(__file__).resolve().parents[1]
    readme = (root / "README.md").read_text()
    section = readme.split("### Read your first flag\n", 1)[1]
    example = section.split("```python\n", 1)[1].split("\n```", 1)[0]
    received = {}

    class Receiver(BaseHTTPRequestHandler):
        def respond(self, body=b"", content_type="application/json"):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.respond(b"{}")

        def do_POST(self):
            path = urlsplit(self.path).path
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if path.startswith("/otel/"):
                received[path] = (self.headers["X-Token"], self.headers["To-Headless"], bool(body))
                self.respond(content_type="application/x-protobuf")
            else:
                received[path] = json.loads(body)["context"]
                self.respond(json.dumps({"key": flag_key, "value": value, "variant": variant,
                                         "reason": "TARGETING_MATCH"}).encode())

        def log_message(self, *args):
            pass

    env = {k: v for k, v in os.environ.items() if not k.startswith(("GFEATURE_", "OTEL_"))}
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            env.update(GFEATURE_ENDPOINT=f"http://127.0.0.1:{server.server_port}", GFEATURE_CLIENT_TOKEN="example",
                       GFEATURE_ENVIRONMENT="development", GFEATURE_MODE="remote_ofrep",
                       FLAG_KEY=flag_key, TARGETING_KEY=targeting_key)
            result = subprocess.run([sys.executable, "-c", example], env=env, cwd=root,
                                    capture_output=True, text=True, timeout=20)
        finally:
            server.shutdown()
            thread.join()

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"{value} {variant} TARGETING_MATCH"
    path = "/v1/gfeature/ofrep/v1/evaluate/flags/" + quote(flag_key, safe="")
    assert received.pop(path) == {"targetingKey": targeting_key}
    assert received == {f"/otel/v1/{signal}": ("example", "true", True) for signal in ("metrics", "traces", "logs")}

"""Fixed lab readiness probe and bounded in-memory Alertmanager sink."""

import argparse
import http.client
import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ALERT = "P11ReadinessUnavailable"
STATES = {"firing", "resolved"}
MAX_BODY = 16 * 1024


def decode_alert(message):
    try:
        status = message["status"]
        group = message["alerts"]
        if status not in STATES or not isinstance(group, list) or len(group) != 1:
            raise ValueError
        event = group[0]
        if event["status"] != status or event["labels"]["alertname"] != ALERT:
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("unexpected local alert payload") from error
    return status


class AlertHistory:
    def __init__(self, max_events=16):
        self._data = deque(maxlen=max_events)
        self._lock = threading.Lock()
        self._sequence = 0

    def record(self, status, now):
        if status not in STATES:
            raise ValueError("unsupported state")
        with self._lock:
            if self._data and self._data[-1]["status"] == status:
                return
            self._sequence += 1
            self._data.append({"sequence": self._sequence, "status": status, "received_unix": now})

    def events(self):
        with self._lock:
            return [event.copy() for event in self._data]


def readiness():
    start = time.monotonic()
    connection = http.client.HTTPConnection("api", 8000, timeout=1.3)
    try:
        connection.request("GET", "/ready")
        response = connection.getresponse()
        ready = response.status == 200 and json.loads(response.read(256)) == {"status": "ready"}
    except (OSError, ValueError, http.client.HTTPException):
        ready = False
    finally:
        connection.close()
    return int(ready), time.monotonic() - start


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(3)

    def log_message(self, *_):
        # Do not log request content, raw labels, or addresses.
        pass

    def send(self, code, payload=b"", kind="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/health":
            self.send(200, b'{"ok":true}')
        elif self.server.role == "probe" and self.path == "/metrics":
            ready, elapsed = readiness()
            body = (
                "# TYPE p11_api_ready gauge\n"
                f"p11_api_ready {ready}\n"
                "# TYPE p11_ready_probe_duration_seconds gauge\n"
                f"p11_ready_probe_duration_seconds {elapsed:.6f}\n"
            ).encode()
            self.send(200, body, "text/plain; version=0.0.4")
        elif self.server.role == "sink" and self.path == "/events":
            self.send(200, json.dumps(self.server.history.events()).encode())
        else:
            self.send(404)

    def do_POST(self):
        if self.server.role != "sink" or self.path != "/alert":
            self.send(404)
            return
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= MAX_BODY:
                raise ValueError
            content = self.rfile.read(length)
            if len(content) != length:
                raise ValueError
            status = decode_alert(json.loads(content))
        except (ValueError, TypeError, OSError):
            self.send(400)
            return
        self.server.history.record(status, time.time())
        self.send(204)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("probe", "sink"))
    args = parser.parse_args()
    port = {"probe": 8090, "sink": 8091}[args.role]
    with ThreadingHTTPServer(("0.0.0.0", port), Handler) as server:
        server.role = args.role
        server.history = AlertHistory()
        server.serve_forever()


if __name__ == "__main__":
    main()

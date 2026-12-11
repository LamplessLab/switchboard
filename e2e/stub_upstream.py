"""Stub OpenAI-compatible upstream for switchboard e2e testing (stdlib only)."""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = sys.argv[2] if len(sys.argv) > 2 else "/tmp/stub.log"


def log(entry):
    with open(LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        log({"path": self.path, "method": "GET"})
        if self.path.rstrip("/") == "/v1/models":
            self._send(200, {"data": [{"id": "stub-text"}, {"id": "stub-vision"}]})
        else:
            self._send(404, {"error": {"message": "not found"}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw)
        except Exception:
            self._send(400, {"error": {"message": "bad json"}})
            return
        model = str(body.get("model", ""))
        stream = bool(body.get("stream"))
        auth = self.headers.get("Authorization", "")
        log({"path": self.path, "model": model, "stream": stream, "auth": auth})

        if "fail500" in model:
            self._send(500, {"error": {"message": "boom 500", "type": "server_error"}})
            return
        if "fail429" in model:
            self._send(429, {"error": {"message": "slow down", "type": "rate_limit"}})
            return
        if "fail400" in model:
            self._send(400, {"error": {"message": "bad request from upstream"}})
            return

        content = f"stub:{model}:msgs={len(body.get('messages') or [])}"
        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for piece in ("hel", "lo ", "world"):
                chunk = {
                    "id": "chatcmpl-stub",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.flush()
            done = {
                "id": "chatcmpl-stub",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3},
            }
            self.wfile.write(f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode())
            self.wfile.flush()
            return

        self._send(
            200,
            {
                "id": "chatcmpl-stub",
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3},
            },
        )


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8970
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()

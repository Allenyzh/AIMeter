import json
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


API_KEY = "local-fake-key"
INPUT_TOKENS = 12
OUTPUT_TOKENS = 4


class FakeUpstream(BaseHTTPRequestHandler):
    def send_json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            self.send_json(200, {"status": "ok"})
        elif path == "/v1/models":
            if self.headers.get("Authorization") == f"Bearer {API_KEY}":
                self.send_json(200, {"object": "list", "data": [{
                    "id": "gpt-4o-mini", "object": "model", "created": 0, "owned_by": "fake-upstream",
                }]})
            elif self.headers.get("x-api-key") == API_KEY:
                model = "claude-sonnet-4-20250514"
                self.send_json(200, {
                    "data": [{"id": model, "type": "model", "display_name": model, "created_at": "2025-05-14T00:00:00Z"}],
                    "has_more": False, "first_id": model, "last_id": model,
                })
            else:
                self.send_json(401, {"error": {"message": "Invalid upstream API key"}})
        else:
            self.send_json(404, {"error": {"message": "Unknown endpoint"}})

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in ("/v1/chat/completions", "/v1/messages"):
            self.send_json(404, {"error": {"message": "Unknown endpoint"}})
            return
        anthropic = path == "/v1/messages"

        def reject(status, error_type, message):
            body = {"error": {"type": error_type, "message": message}}
            if anthropic:
                body["type"] = "error"
            self.send_json(status, body)

        if anthropic:
            authorized = self.headers.get("x-api-key") == API_KEY
        else:
            authorized = self.headers.get("Authorization") == f"Bearer {API_KEY}"
        if not authorized:
            reject(401, "authentication_error", "Invalid upstream API key")
            return
        if anthropic and not self.headers.get("anthropic-version"):
            reject(400, "invalid_request_error", "anthropic-version is required")
            return

        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1024 * 1024:
                raise ValueError
            body = json.loads(self.rfile.read(size))
        except (ValueError, RecursionError):
            reject(400, "invalid_request_error", "Expected a JSON body of up to 1 MiB")
            return
        if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"].strip():
            reject(400, "invalid_request_error", "A model name is required")
            return
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages or not all(
            isinstance(message, dict) and isinstance(message.get("role"), str) for message in messages
        ):
            reject(400, "invalid_request_error", "Expected a non-empty array of messages with roles")
            return
        if anthropic and (type(body.get("max_tokens")) is not int or body["max_tokens"] <= 0):
            reject(400, "invalid_request_error", "max_tokens must be a positive integer")
            return
        if body.get("stream"):
            reject(400, "invalid_request_error", "This fake upstream supports only non-streaming requests")
            return

        request_id = uuid.uuid4().hex
        if anthropic:
            self.send_json(200, {
                "id": f"msg_{request_id}",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": "fake Anthropic reply"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS},
            })
        else:
            self.send_json(200, {
                "id": f"chatcmpl-{request_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body["model"],
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "fake OpenAI reply"},
                    "finish_reason": "stop",
                }],
                "usage": {
                    "prompt_tokens": INPUT_TOKENS,
                    "completion_tokens": OUTPUT_TOKENS,
                    "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS,
                },
            })


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), FakeUpstream).serve_forever()

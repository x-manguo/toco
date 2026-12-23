"""Tiny OpenAI-to-Gemini compatibility proxy for MobileWorld's simulated User Agent.

MobileWorld's `tasks/utils.py::user_agent_answer_question` sends `frequency_penalty`,
`presence_penalty`, and `seed` to the OpenAI Chat Completions endpoint, which Google's
Gemini OpenAI-compatible API rejects with HTTP 400 (`Unknown name`).

This zero-dependency proxy strips unsupported fields and transparently forwards the
request (including the caller's `Authorization` header) to Google's OpenAI endpoint.
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import urllib.error
import urllib.request

_DEFAULT_UPSTREAM = "https://generativelanguage.googleapis.com/v1beta/openai"
_UNSUPPORTED_FIELDS = frozenset({"frequency_penalty", "presence_penalty", "seed"})


def sanitize_chat_payload(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if k not in _UNSUPPORTED_FIELDS}


def make_handler(upstream_base: str) -> type[BaseHTTPRequestHandler]:
    upstream = upstream_base.rstrip("/")

    class _ProxyHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw_body.decode("utf-8"))
                if isinstance(data, dict):
                    data = sanitize_chat_payload(data)
                out_body = json.dumps(data).encode("utf-8")
            except Exception:
                out_body = raw_body

            path = self.path
            if path.startswith("/v1/"):
                path = path[3:]
            target_url = f"{upstream}{path}"

            headers = {"Content-Type": "application/json"}
            auth = self.headers.get("Authorization")
            if auth:
                headers["Authorization"] = auth

            req = urllib.request.Request(target_url, data=out_body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body = resp.read()
                    self.send_response(resp.status)
                    self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            except urllib.error.HTTPError as err:
                body = err.read()
                self.send_response(err.code)
                self.send_header("Content-Type", err.headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                err_body = json.dumps({"error": {"message": f"{type(exc).__name__}: {exc}"}}).encode("utf-8")
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_body)))
                self.end_headers()
                self.wfile.write(err_body)

    return _ProxyHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="OpenAI-to-Gemini User-Agent proxy for MobileWorld")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--upstream", default=_DEFAULT_UPSTREAM)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.upstream))
    print(f"user_agent_proxy listening on http://{args.host}:{args.port} -> {args.upstream}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

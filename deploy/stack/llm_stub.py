"""A stand-in for the model server in the simulated production stack.

Production refuses `SIMULATION_MODE`, so the stack needs something that speaks
the OpenAI chat-completions protocol. This is not a model: it answers each kind
of request the pipeline makes with a fixed, deterministic rule, so the stack
test checks the wiring (auth, storage, queue, retrieval, the HTTP contract with
a model server) and says nothing about answer quality.

* planning request (asks for a JSON plan): a plan that searches for the query;
* a request with `logprobs` (the answerability judge): the token "Yes";
* anything else (synthesis and the post-answer checks): text quoted from the
  `<source>` block that shares the most words with the question, with its
  filename cited.

Standard library only, so it runs in a bare `python:3.12-slim` container.

Run: python llm_stub.py [--host 0.0.0.0] [--port 8001]
"""

from __future__ import annotations

import argparse
import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL_ID = "stack-stub"
_WORD = re.compile(r"[A-Za-z0-9-]+")


def _extract_sources(text: str) -> list[tuple[str, str]]:
    """(filename, content) for every <source file="...">\\n...\\n</source> block, in linear time."""
    opening, closing = '<source file="', "\n</source>"
    sources: list[tuple[str, str]] = []
    start = text.find(opening)
    name_end = -1  # next '"' seen so far; only moves forward
    tag_end = -1  # next ">" seen so far; only moves forward, so no stretch is scanned twice
    while start != -1:
        name_start = start + len(opening)
        if name_end < name_start:
            name_end = text.find('"', name_start)
            if name_end == -1:
                break
        if tag_end <= name_end:
            tag_end = text.find(">", name_end + 1)
            if tag_end == -1:
                break
        resume = start + 1
        if text.startswith("\n", tag_end + 1):
            content_start = tag_end + 2
            content_end = text.find(closing, content_start)
            if content_end == -1:
                break  # later blocks start further on, so none of them can close either
            sources.append((text[name_start:name_end], text[content_start:content_end]))
            resume = content_end + len(closing)
        start = text.find(opening, resume)
    return sources


def _extract_query(text: str) -> str:
    """Text inside the first <user_query>...</user_query>, or "" when there is none."""
    opening = "<user_query>"
    start = text.find(opening)
    if start == -1:
        return ""
    start += len(opening)
    end = text.find("</user_query>", start)
    return "" if end == -1 else text[start:end]


def _text_of(messages: list[dict], role: str) -> str:
    return "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == role)


def reply_for(payload: dict) -> str:
    messages = payload.get("messages") or []
    system, user = _text_of(messages, "system"), _text_of(messages, "user")
    if "sub_queries" in system:
        query = user.split("Claims Query:", 1)[-1].strip() or "claims guideline"
        return json.dumps({"needs_global_policies": True, "needs_claim_dossier": False, "sub_queries": [query]})
    if payload.get("logprobs"):
        return "Yes"
    sources = _extract_sources(user)
    if not sources:
        return "The provided sources do not answer this question."
    wanted = {word.lower() for word in _WORD.findall(_extract_query(user))}
    # max() keeps the first of equals, so with no overlap this is the top-ranked source.
    filename, content = max(sources, key=lambda item: len(wanted & {w.lower() for w in _WORD.findall(item[1])}))
    content = " ".join(content.split())
    sentence = content[:240]
    return f'According to {filename}: "{sentence}" [{filename}]'


def completion(payload: dict) -> dict:
    text = reply_for(payload)
    choice: dict = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}
    if payload.get("logprobs"):
        choice["logprobs"] = {"content": [{"token": text, "logprob": -0.01, "top_logprobs": [
            {"token": "Yes", "logprob": -0.01}, {"token": "No", "logprob": -4.6}]}]}
    return {"id": "chatcmpl-stub", "object": "chat.completion", "created": int(time.time()),
            "model": payload.get("model") or MODEL_ID, "choices": [choice],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests_seen = 0  # chat completions served; read by the stack test at /stub/stats

    def log_message(self, format, *args):  # noqa: A002 - signature fixed by the base class
        return  # prompts carry document text; never write them to the log

    def _json(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        if self.path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": MODEL_ID, "object": "model"}]})
        elif self.path == "/stub/stats":
            self._json(200, {"chat_completions": Handler.requests_seen})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if self.path != "/v1/chat/completions":
            self._json(404, {"error": "not found"})
            return
        try:
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            self._json(400, {"error": "invalid JSON"})
            return
        Handler.requests_seen += 1
        if not payload.get("stream"):
            self._json(200, completion(payload))
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        base = {"id": "chatcmpl-stub", "object": "chat.completion.chunk", "model": payload.get("model") or MODEL_ID}
        for word in re.findall(r"\S+\s*", reply_for(payload)):
            chunk = {**base, "choices": [{"index": 0, "delta": {"content": word}, "finish_reason": None}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        done = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        self.wfile.write(f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode())
        self.close_connection = True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@contextmanager
def serving(*lines, status=200, cut=False, first=(), hang=False):
    seen: list[dict] = []
    early = list(first)
    over = threading.Event()

    class Answer(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["content-length"]))
            seen.append({"path": self.path, "headers": dict(self.headers), "json": json.loads(raw)})
            if early:
                code, headers, text = early.pop(0)
                self.send_response(code)
                for k, v in {**headers, "content-length": str(len(text))}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(text.encode())
                return
            body = "".join(x + "\n" for x in lines).encode()
            self.send_response(status)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(body) + (100 if cut or hang else 0)))
            self.end_headers()
            self.wfile.write(body)
            if hang:
                self.wfile.flush()
                over.wait(20)
            self.close_connection = True

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    finally:
        over.set()
        srv.shutdown()
        srv.server_close()


def sse(*events, done=True) -> list[str]:
    return [x for e in events for x in (f"data: {json.dumps(e)}", "")] + (["data: [DONE]", ""] if done else [])


def said(text: str | None = None, finish: str | None = None, **delta) -> dict:
    return {"choices": [{"delta": {**({"content": text} if text is not None else {}), **delta}, "finish_reason": finish}]}


def claude_reply(text="ok") -> list[str]:
    usage = {"input_tokens": 3, "output_tokens": 1}
    events = [
        {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5",
                                              "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 1}},
        {"type": "message_stop"}]
    return [x for e in events for x in (f"event: {e['type']}", f"data: {json.dumps(e)}", "")]

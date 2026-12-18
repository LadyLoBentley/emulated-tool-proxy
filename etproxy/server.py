"""HTTP server: OpenAI-compatible front, emulated tools toward the upstream."""

from __future__ import annotations

import json
import logging
import os
import ssl
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import emulation as em
from .config import Config

log = logging.getLogger("etproxy")


class UpstreamError(Exception):
    def __init__(self, status: int, body: bytes):
        super().__init__(f"upstream returned HTTP {status}")
        self.status, self.body = status, body


def _dump(cfg: Config, tag: str, data) -> None:
    if not cfg.log_dir:
        return
    os.makedirs(cfg.log_dir, exist_ok=True)
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}-{tag}"
    path = os.path.join(cfg.log_dir, name + (".json" if not isinstance(data, str) else ".txt"))
    with open(path, "w", encoding="utf-8") as f:
        f.write(data if isinstance(data, str) else json.dumps(data, indent=2, ensure_ascii=False))


_ssl_cache = {}


def ssl_context(cfg: Config) -> ssl.SSLContext:
    key = (cfg.ca_file, cfg.client_cert, cfg.client_key)
    if key not in _ssl_cache:
        ctx = ssl.create_default_context()
        if cfg.ca_file:
            ctx.load_verify_locations(cafile=cfg.ca_file)
        if cfg.client_cert:
            ctx.load_cert_chain(cfg.client_cert, cfg.client_key or None)
        _ssl_cache[key] = ctx
    return _ssl_cache[key]


def upstream_open(cfg: Config, path: str, body: dict | None, auth: str | None, method: str = "POST"):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if cfg.upstream_api_key:
        headers["Authorization"] = f"Bearer {cfg.upstream_api_key}"
    elif auth:
        headers["Authorization"] = auth
    headers.update(cfg.upstream_headers)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(cfg.upstream_url + path, data=data, headers=headers, method=method)
    try:
        return urllib.request.urlopen(req, timeout=cfg.timeout, context=ssl_context(cfg))
    except urllib.error.HTTPError as e:
        raise UpstreamError(e.code, e.read()) from None


def iter_sse(resp):
    """Yield parsed JSON objects from an SSE response."""
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            return
        try:
            yield json.loads(payload)
        except json.JSONDecodeError:
            log.warning("bad SSE line from upstream: %r", payload[:200])


# --------------------------------------------------------------------------
# Building OpenAI-shaped responses
# --------------------------------------------------------------------------

def _chunk(base: dict, delta: dict, finish=None) -> dict:
    return {
        "id": base.get("id", "chatcmpl-etp"),
        "object": "chat.completion.chunk",
        "created": base.get("created", int(time.time())),
        "model": base.get("model", ""),
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def finalize_message(text: str, finish_reason: str | None):
    visible, calls, errors = em.parse_tool_calls(text)
    if errors:
        log.warning("could not parse %d tool call block(s): %s", len(errors), [e[:200] for e in errors])
    if calls:
        return {"role": "assistant", "content": visible or None, "tool_calls": calls}, "tool_calls"
    return {"role": "assistant", "content": text}, finish_reason or "stop"


class Handler(BaseHTTPRequestHandler):
    cfg: Config  # set by make_server
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.debug("%s - " + fmt, self.address_string(), *args)

    # ---- helpers ----
    def _send_json(self, status: int, obj) -> None:
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _start_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _sse(self, obj) -> None:
        payload = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        self.wfile.write(f"data: {payload}\n\n".encode())
        self.wfile.flush()

    def _error(self, status: int, msg: str) -> None:
        self._send_json(status, {"error": {"message": msg, "type": "proxy_error"}})

    # ---- routes ----
    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        if path in ("/v1/models", "/models"):
            try:
                with upstream_open(self.cfg, "/models", None, self.headers.get("Authorization"), "GET") as r:
                    self._send_json(r.status, r.read())
            except UpstreamError as e:
                self._send_json(e.status, e.body)
            except OSError as e:
                self._error(502, f"upstream unreachable: {e}")
        elif path in ("", "/health"):
            self._send_json(200, {"ok": True})
        else:
            self._error(404, "not found")

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        if path not in ("/v1/chat/completions", "/chat/completions"):
            return self._error(404, "only /v1/chat/completions is supported")
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except json.JSONDecodeError:
            return self._error(400, "invalid JSON body")

        cfg = self.cfg
        if cfg.tools_allow and body.get("tools"):
            body["tools"] = [t for t in body["tools"] if (t.get("function") or t).get("name") in cfg.tools_allow]
        had_tools = bool(body.get("tools"))
        new = em.rewrite_request(body, cfg)
        if had_tools:
            before = len(json.dumps(body.get("tools")))
            after = len(new["messages"][0]["content"]) if isinstance(new["messages"][0].get("content"), str) else 0
            log.info("emulating %d tools (native schema %d chars -> prompt section ~%d chars incl. system)",
                     len(body["tools"]), before, after)
        _dump(cfg, "client-request", body)
        _dump(cfg, "upstream-request", new)

        client_stream = bool(body.get("stream"))
        auth = self.headers.get("Authorization")
        try:
            if client_stream and cfg.upstream_stream:
                self._stream(new, auth, had_tools)
            else:
                self._non_stream(new, auth, had_tools, client_stream)
        except UpstreamError as e:
            log.warning("upstream HTTP %s: %s", e.status, e.body[:500])
            self._send_json(e.status, e.body)
        except (BrokenPipeError, ConnectionResetError):
            log.info("client disconnected")
        except OSError as e:
            self._error(502, f"upstream unreachable: {e}")

    # ---- non-streaming upstream ----
    def _non_stream(self, new: dict, auth, had_tools: bool, client_stream: bool):
        new = dict(new, stream=False)
        new.pop("stream_options", None)
        with upstream_open(self.cfg, "/chat/completions", new, auth) as r:
            resp = json.loads(r.read())
        _dump(self.cfg, "upstream-response", resp)
        choice = (resp.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        text = em._content_text(msg.get("content"))
        if had_tools:
            message, finish = finalize_message(text, choice.get("finish_reason"))
        else:
            message, finish = {"role": "assistant", "content": text}, choice.get("finish_reason") or "stop"
        if msg.get("reasoning_content"):
            message["reasoning_content"] = msg["reasoning_content"]

        if not client_stream:
            resp["choices"] = [{"index": 0, "message": message, "finish_reason": finish}]
            return self._send_json(200, resp)

        self._start_sse()
        self._sse(_chunk(resp, {"role": "assistant", "content": ""}))
        if message.get("reasoning_content"):
            self._sse(_chunk(resp, {"reasoning_content": message["reasoning_content"]}))
        if message.get("content"):
            self._sse(_chunk(resp, {"content": message["content"]}))
        for i, tc in enumerate(message.get("tool_calls") or []):
            self._sse(_chunk(resp, {"tool_calls": [dict(tc, index=i)]}))
        last = _chunk(resp, {}, finish)
        if resp.get("usage"):
            last["usage"] = resp["usage"]
        self._sse(last)
        self._sse("[DONE]")

    # ---- streaming upstream ----
    def _stream(self, new: dict, auth, had_tools: bool):
        new = dict(new, stream=True)
        r = upstream_open(self.cfg, "/chat/completions", new, auth)
        self._start_sse()
        base, usage, finish = {}, None, None
        pending, tool_buf, in_tool = "", "", False
        full = []
        sent_role = False

        def emit_text(t: str):
            if t:
                self._sse(_chunk(base, {"content": t}))

        with r:
            for ev in iter_sse(r):
                if not base:
                    base = {k: ev.get(k) for k in ("id", "created", "model") if ev.get(k) is not None}
                if not sent_role:
                    self._sse(_chunk(base, {"role": "assistant", "content": ""}))
                    sent_role = True
                if ev.get("usage"):
                    usage = ev["usage"]
                for ch in ev.get("choices") or []:
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
                    delta = ch.get("delta") or {}
                    if delta.get("reasoning_content"):
                        self._sse(_chunk(base, {"reasoning_content": delta["reasoning_content"]}))
                    piece = em._content_text(delta.get("content"))
                    if not piece:
                        continue
                    full.append(piece)
                    if not had_tools:
                        emit_text(piece)
                        continue
                    if in_tool:
                        tool_buf += piece
                        continue
                    pending += piece
                    idx = pending.find(em.OPEN_TAG)
                    if idx != -1:
                        emit_text(pending[:idx].rstrip())
                        tool_buf, pending, in_tool = pending[idx:], "", True
                    else:
                        keep = em.partial_tag_suffix(pending)
                        emit_text(pending[: len(pending) - keep])
                        pending = pending[len(pending) - keep :]

        if not sent_role:
            self._sse(_chunk(base, {"role": "assistant", "content": ""}))
        _dump(self.cfg, "upstream-stream-text", "".join(full))

        calls = []
        if in_tool:
            _, calls, errors = em.parse_tool_calls(tool_buf)
            if errors:
                log.warning("could not parse %d tool call block(s): %s", len(errors), [e[:200] for e in errors])
            if not calls:
                emit_text(tool_buf)  # show what the model wrote rather than lose it
        else:
            emit_text(pending)

        for i, tc in enumerate(calls):
            self._sse(_chunk(base, {"tool_calls": [dict(tc, index=i)]}))
        last = _chunk(base, {}, "tool_calls" if calls else (finish or "stop"))
        if usage:
            last["usage"] = usage
        self._sse(last)
        self._sse("[DONE]")


def make_server(cfg: Config) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"cfg": cfg})
    srv = ThreadingHTTPServer((cfg.host, cfg.port), handler)
    srv.daemon_threads = True
    return srv

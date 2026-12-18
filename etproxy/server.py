"""HTTP server: OpenAI-compatible front, emulated tools toward the upstream."""

from __future__ import annotations

import json
import logging
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import context_mode as cm
from . import emulation as em
from .config import Config

log = logging.getLogger("etproxy")


class UpstreamError(Exception):
    def __init__(self, status: int, body: bytes, method: str = "", url: str = "", sent: dict | None = None):
        super().__init__(f"upstream returned HTTP {status}")
        self.status, self.body, self.method, self.url = status, body, method, url
        self.sent = sent or {}

    def describe(self) -> str:
        bits = []
        if "stream" in self.sent:
            bits.append(f"stream={str(bool(self.sent.get('stream'))).lower()}")
        if self.sent.get("tools"):
            bits.append(f"{len(self.sent['tools'])} native tools")
        if self.sent.get("model"):
            bits.append(f"model={self.sent['model']}")
        msg = f"genAI.mil returned HTTP {self.status} for {self.method} {self.url}"
        if bits:
            msg += f" ({', '.join(bits)})"
        msg += f". Response: {self.body[:300].decode('utf-8', 'replace')!r}"
        if self.status in (400, 404, 405, 415, 422):
            if self.sent.get("stream"):
                msg += " Hint: the endpoint may not support streaming; set upstream.stream to false."
            if self.sent.get("tools"):
                msg += " Hint: it may not accept native tool definitions; use tools.mode \"emulate\"."
            if self.status == 404 and not self.sent.get("stream") and not self.sent.get("tools"):
                msg += " Hint: check upstream.baseURL and the model name."
        return msg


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


_opener_cache = {}


def opener(cfg: Config):
    key = (cfg.upstream_proxy, cfg.ca_file, cfg.client_cert, cfg.client_key)
    if key not in _opener_cache:
        handlers = [urllib.request.HTTPSHandler(context=ssl_context(cfg))]
        if cfg.upstream_proxy:
            handlers.append(urllib.request.ProxyHandler({"http": cfg.upstream_proxy, "https": cfg.upstream_proxy}))
        # Otherwise urllib uses HTTP(S)_PROXY env vars, or the Windows/macOS system proxy settings.
        _opener_cache[key] = urllib.request.build_opener(*handlers)
    return _opener_cache[key]


def explain_unreachable(cfg: Config, e: OSError) -> str:
    """Turn a low-level network error into advice a person can act on."""
    reason = getattr(e, "reason", e)
    host = urllib.parse.urlsplit(cfg.upstream_url).hostname or cfg.upstream_url
    if isinstance(reason, socket.gaierror) or getattr(reason, "errno", None) in (11001, 11004, -2, -3, 8):
        return (f"can't find the host '{host}' (DNS lookup failed: {reason}). Check upstream.baseURL in "
                f"proxy.jsonc, that this computer is on the RDTE network, and whether you need upstream.proxy.")
    if isinstance(reason, ssl.SSLCertVerificationError):
        return (f"TLS certificate for '{host}' is not trusted ({reason.verify_message}). "
                f"Set upstream.caFile to a PEM bundle of the DoD root CAs.")
    if isinstance(reason, ConnectionRefusedError):
        return f"'{host}' refused the connection. Check the port in upstream.baseURL."
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return f"timed out talking to '{host}'. Check the network, or raise upstream.timeout."
    return f"upstream unreachable: {e}"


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
        return opener(cfg).open(req, timeout=cfg.timeout)
    except urllib.error.HTTPError as e:
        raise UpstreamError(e.code, e.read(), method, cfg.upstream_url + path, body) from None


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

    def send_error(self, code, message=None, explain=None):
        if code == 400 and self.raw_requestline[:1] == b"\x16":
            log.warning("got an HTTPS (TLS) connection on the plain-HTTP port. In opencode.jsonc, "
                        "baseURL must start with http:// not https://")
        super().send_error(code, message, explain)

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
        self._sse_started = True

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
                log.warning(e.describe())
                self._send_json(e.status, e.body)
            except OSError as e:
                msg = explain_unreachable(self.cfg, e)
                log.error(msg)
                self._error(502, msg)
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
        self._sse_started = False
        if cfg.tools_allow and body.get("tools"):
            body["tools"] = [t for t in body["tools"] if (t.get("function") or t).get("name") in cfg.tools_allow]
        if cfg.tool_mode == "context" and body.get("tools"):
            try:
                return self._context(body, self.headers.get("Authorization"), bool(body.get("stream")))
            except UpstreamError as e:
                log.warning(e.describe())
                return self._send_json(e.status, e.body)
            except (BrokenPipeError, ConnectionResetError):
                return log.info("client disconnected")
            except OSError as e:
                msg = explain_unreachable(cfg, e)
                log.error(msg)
                return self._error(502, msg)
        had_tools = bool(body.get("tools")) and cfg.tool_mode != "native"
        new = em.rewrite_request(body, cfg)
        if cfg.tool_mode == "native" and body.get("tools"):
            log.info("native tools: %d tools, schema %d -> %d chars", len(body["tools"]),
                     len(json.dumps(body["tools"])), len(json.dumps(new.get("tools"))))
        if had_tools:
            before = len(json.dumps(body.get("tools")))
            after = len(new["messages"][0]["content"]) if isinstance(new["messages"][0].get("content"), str) else 0
            log.info("tool block placed in: %s; %d coding rules", cfg.tool_placement, len(cfg.rules))
            log.info("emulating %d tools (native schema %d chars -> prompt section ~%d chars incl. system)",
                     len(body["tools"]), before, after)
        if cfg.log_prompt:
            log.info("---- prompt sent to genAI.mil (%d messages) ----", len(new.get("messages", [])))
            for m in new.get("messages", []):
                text = em._content_text(m.get("content"))
                if len(text) > 4000:
                    text = text[:2000] + f"\n... [{len(text) - 4000} chars cut] ...\n" + text[-2000:]
                log.info("[%s]\n%s", m.get("role"), text)
            log.info("---- end of prompt ----")
        _dump(cfg, "client-request", body)
        _dump(cfg, "upstream-request", new)

        client_stream = bool(body.get("stream"))
        auth = self.headers.get("Authorization")
        try:
            if had_tools and cfg.retry_refusals > 0:
                # Need the whole reply to spot a refusal before opencode sees it.
                self._non_stream(new, auth, had_tools, client_stream)
            elif client_stream and cfg.upstream_stream:
                self._stream(new, auth, had_tools)
            else:
                self._non_stream(new, auth, had_tools, client_stream)
        except UpstreamError as e:
            log.warning(e.describe())
            self._send_json(e.status, e.body)
        except (BrokenPipeError, ConnectionResetError):
            log.info("client disconnected")
        except OSError as e:
            msg = explain_unreachable(cfg, e)
            log.error(msg)
            if not self._sse_started:
                self._error(502, msg)
            else:
                self._sse({"error": {"message": msg, "type": "proxy_error"}})

    # ---- non-streaming upstream ----
    def _non_stream(self, new: dict, auth, had_tools: bool, client_stream: bool):
        new = dict(new, stream=False)
        new.pop("stream_options", None)
        tries = self.cfg.retry_refusals if had_tools else 0
        for attempt in range(tries + 1):
            with upstream_open(self.cfg, "/chat/completions", new, auth) as r:
                resp = json.loads(r.read())
            _dump(self.cfg, "upstream-response", resp)
            reply = em._content_text(((resp.get("choices") or [{}])[0].get("message") or {}).get("content"))
            if self.cfg.log_prompt:
                log.info("---- model reply ----\n%s\n---- end of reply ----", reply)
            if attempt < tries and em.looks_like_refusal(reply):
                log.warning("model said it has no access instead of calling a tool; asking again (%d/%d)",
                            attempt + 1, tries)
                new = dict(new, messages=new["messages"] + [
                    {"role": "assistant", "content": reply},
                    {"role": "user", "content": em.RETRY_NUDGE},
                ])
                continue
            break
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

    # ---- context mode ----
    def _respond(self, base: dict, message: dict, finish: str, client_stream: bool, usage=None):
        if not client_stream:
            out = {"id": base.get("id", "chatcmpl-etp"), "object": "chat.completion",
                   "created": base.get("created", int(time.time())), "model": base.get("model", ""),
                   "choices": [{"index": 0, "message": message, "finish_reason": finish}]}
            if usage:
                out["usage"] = usage
            return self._send_json(200, out)
        self._start_sse()
        self._sse(_chunk(base, {"role": "assistant", "content": ""}))
        if message.get("content"):
            self._sse(_chunk(base, {"content": message["content"]}))
        for i, tc in enumerate(message.get("tool_calls") or []):
            self._sse(_chunk(base, {"tool_calls": [dict(tc, index=i)]}))
        last = _chunk(base, {}, finish)
        if usage:
            last["usage"] = usage
        self._sse(last)
        self._sse("[DONE]")

    def _context(self, body: dict, auth, client_stream: bool):
        cfg = self.cfg
        msgs = body.get("messages") or []
        base = {"model": body.get("model", "")}
        tool_names = {(t.get("function") or t).get("name") for t in body.get("tools") or []}

        # Step 4b: opencode has read the files; now hand over the edits.
        stash = cm.pending_for(msgs)
        if stash:
            log.info("context mode: sending %d change(s) to opencode", len(stash["calls"]))
            return self._respond(base, {"role": "assistant", "content": None, "tool_calls": stash["calls"]},
                                 "tool_calls", client_stream)

        # Step 5: our changes came back. Finish without a model call if all went well.
        done = cm.finished_batch(msgs)
        if done and done[1] and not done[2]:
            log.info("context mode: %d change(s) applied", len(done[0]))
            return self._respond(base, {"role": "assistant", "content": f"Applied {len(done[0])} change(s)."},
                                 "stop", client_stream)

        root = cm.find_workspace(msgs, cfg)
        if not root or not os.path.isdir(root):
            msg = ("Context mode needs the project folder. opencode didn't say where it is, so set "
                   '"context": {"workspace": "C:/path/to/project"} in proxy.jsonc (or --workspace).')
            log.error(msg + f" (got {root!r})")
            return self._respond(base, {"role": "assistant", "content": msg}, "stop", client_stream)

        history = cm.render_history(msgs, root)
        extra, notes, usage = [], [], None
        reply, edits, deletes, runs, needs, resolved, problems, explanation = "", [], [], [], [], [], [], ""
        for round_no in range(cfg.context_rounds + 1):
            context_text, shown = cm.build_context(root, history, extra, cfg)
            system = cm.INSTRUCTIONS
            if em.rules_text(cfg):
                system += "\n" + em.rules_text(cfg) + "\n"
            convo = [dict(m) for m in history] + notes
            if convo and convo[0].get("role") == "user":
                convo[0] = em._prepend_text(convo[0], context_text + "\n\n---\n\n")
            else:
                convo.insert(0, {"role": "user", "content": context_text})
            req = {k: v for k, v in body.items() if k not in em.NATIVE_TOOL_KEYS and k not in ("messages", "stream_options")}
            req.update(stream=False, messages=[{"role": "system", "content": system}] + convo)
            if cfg.tool_placement == "user":
                req["messages"] = [m for m in req["messages"] if m["role"] != "system"]
                req["messages"][0] = em._prepend_text(req["messages"][0], system + "\n\n---\n\n")
            _dump(cfg, "context-request", req)
            log.info("context mode: round %d, project %s, %d file(s) sent: %s", round_no + 1, root, len(shown),
                     ", ".join(shown) or "none")
            if cfg.log_prompt:
                log.info("---- prompt sent to genAI.mil (%d messages) ----", len(req["messages"]))
                for m in req["messages"]:
                    t = em._content_text(m["content"])
                    if len(t) > 4000:
                        t = t[:2000] + f"\n... [{len(t) - 4000} chars cut] ...\n" + t[-2000:]
                    log.info("[%s]\n%s", m["role"], t)
                log.info("---- end of prompt ----")
            with upstream_open(cfg, "/chat/completions", req, auth) as r:
                resp = json.loads(r.read())
            base = {k: resp.get(k) for k in ("id", "created", "model") if resp.get(k) is not None} or base
            usage = resp.get("usage") or usage
            reply = em._content_text(((resp.get("choices") or [{}])[0].get("message") or {}).get("content"))
            _dump(cfg, "context-reply", reply)
            if cfg.log_prompt:
                log.info("---- model reply ----\n%s\n---- end of reply ----", reply)

            explanation, edits, deletes, runs, needs = cm.parse_reply(reply, root)
            if not edits and not needs and not deletes and not runs and round_no < cfg.context_rounds:
                # The model talks about files it wasn't shown: fetch them and ask again.
                missing = [f for f in cm.unseen_mentions(reply, root, shown, cfg) if f not in extra]
                if missing:
                    log.info("context mode: model mentioned files it hasn't seen, adding %s", ", ".join(missing))
                    extra += missing
                    notes = notes + [{"role": "assistant", "content": reply}, {"role": "user", "content":
                                     "I've added those files above. Please continue with the task."}]
                    continue
            if needs and not edits and round_no < cfg.context_rounds:
                answers, added = [], []
                for item in needs:
                    text, whole = cm.lookup(root, item, cfg)
                    if text:
                        answers.append(text)
                    if whole and whole not in extra:
                        extra.append(whole)
                        added.append(whole)
                log.info("context mode: model looked up %s", ", ".join(i if isinstance(i, str) else f"{i[0]} {i[1]}"
                                                                   for i in needs))
                if added:
                    answers.append("Added to the code above: " + ", ".join(added))
                notes = notes + [{"role": "assistant", "content": reply},
                                 {"role": "user", "content": "\n\n".join(answers) + "\n\nContinue with the task."}]
                continue
            resolved, problems = cm.check_edits(root, edits)
            if problems and round_no < cfg.context_rounds:
                log.warning("context mode: %d block(s) did not match; asking the model to fix them", len(problems))
                notes = notes + [{"role": "assistant", "content": reply}, {"role": "user", "content":
                                 "Some SEARCH/REPLACE blocks could not be applied:\n\n" + "\n\n".join(problems) +
                                 "\n\nPlease resend ALL your changes with corrected blocks."}]
                continue
            break

        if problems:
            explanation += "\n\n(Some changes could not be applied: " + "; ".join(p.split("\n")[0] for p in problems) + ")"
        reads, actions = cm.to_tool_calls(root, resolved, deletes, runs, tool_names)
        if not actions:
            return self._respond(base, {"role": "assistant", "content": reply if not (edits or needs) else explanation},
                                 "stop", client_stream, usage)
        cm.remember(reads, actions, explanation)
        first = reads or actions
        log.info("context mode: %d edit(s), %d delete(s), %d command(s)%s", len(resolved), len(deletes), len(runs),
                 f"; reading {len(reads)} file(s) first" if reads else "")
        return self._respond(base, {"role": "assistant", "content": explanation or None, "tool_calls": first},
                             "tool_calls", client_stream, usage)

    # ---- streaming upstream ----
    def _stream(self, new: dict, auth, had_tools: bool):
        try:
            r = upstream_open(self.cfg, "/chat/completions", dict(new, stream=True), auth)
        except UpstreamError as e:
            if e.status not in (400, 404, 405, 415, 422, 501):
                raise
            log.warning("%s -- retrying without streaming, and not streaming from now on", e.describe())
            self.cfg.upstream_stream = False
            return self._non_stream(new, auth, had_tools, True)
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
        if self.cfg.log_prompt:
            log.info("---- model reply ----\n%s\n---- end of reply ----", "".join(full))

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


_DISCONNECTS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, socket.timeout)


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        err = sys.exc_info()[1]
        if isinstance(err, _DISCONNECTS):
            # Normal when opencode closes or drops a connection (on Windows: WinError 10053/10054).
            log.debug("client %s closed the connection: %s", client_address[0], err)
            return
        log.exception("error handling request from %s", client_address[0])


def make_server(cfg: Config) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"cfg": cfg})
    srv = Server((cfg.host, cfg.port), handler)
    srv.daemon_threads = True
    return srv

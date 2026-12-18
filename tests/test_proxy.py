import json
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from etproxy import emulation as em
from etproxy.config import Config, _strip_jsonc
from etproxy.server import make_server

TOOLS = [
    {"type": "function", "function": {
        "name": "bash",
        "description": "Executes a given bash command in a persistent shell session. " + "Lots of detail. " * 200,
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string", "description": "The command to execute"},
            "timeout": {"type": "number", "description": "Optional timeout in ms"},
        }, "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "edit", "description": "Edit a file.",
        "parameters": {"type": "object", "properties": {
            "filePath": {"type": "string"}, "mode": {"type": "string", "enum": ["a", "b"]},
            "edits": {"type": "array", "items": {"type": "object", "properties": {"old": {"type": "string"}}}},
        }, "required": ["filePath"]}}},
]


class FakeUpstream(BaseHTTPRequestHandler):
    reply_text = ""
    reply_queue = []
    last_body = None

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).last_body = body
        text = type(self).reply_queue.pop(0) if type(self).reply_queue else type(self).reply_text
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for i in range(0, len(text), 3):  # tiny chunks to split tags
                ev = {"id": "x", "model": "m", "choices": [{"index": 0, "delta": {"content": text[i:i + 3]}}]}
                self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
            ev = {"id": "x", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}}
            self.wfile.write(f"data: {json.dumps(ev)}\n\ndata: [DONE]\n\n".encode())
        else:
            data = json.dumps({"id": "x", "model": "m", "choices": [
                {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


def start(srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class UnitTests(unittest.TestCase):
    def test_prompt_is_compact(self):
        p = em.build_tool_prompt(TOOLS)
        self.assertIn("- command: string — The command to execute", p)
        self.assertIn("- timeout?: number", p)
        self.assertIn('- mode?: "a"|"b"', p)
        self.assertIn("- edits?: {old?: string}[]", p)
        # Fixed instructions aside, a realistic tool set shrinks a lot.
        many = [{"type": "function", "function": dict(t["function"], name=f'{t["function"]["name"]}{i}')}
                for i in range(6) for t in TOOLS]
        self.assertLess(len(em.build_tool_prompt(many)), len(json.dumps(many)) / 3)
        self.assertIn("text-based tool protocol", p)
        self.assertIn('{"name": "bash", "arguments": {"command": "ls"', p)

    def test_parse_basic_and_parallel(self):
        t = 'Let me look.\n<tool_call>\n{"name":"bash","arguments":{"command":"ls"}}\n</tool_call>\n<tool_call>{"name":"edit","arguments":{"filePath":"a"}}</tool_call>'
        vis, calls, errs = em.parse_tool_calls(t)
        self.assertEqual(vis, "Let me look.")
        self.assertEqual([c["function"]["name"] for c in calls], ["bash", "edit"])
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"command": "ls"})
        self.assertEqual(errs, [])

    def test_parse_lenient(self):
        t = '<tool_call>\n```json\n{"name":"bash","arguments":{"command":"ls"}\n```'  # fence, missing brace, no close tag
        _, calls, _ = em.parse_tool_calls(t)
        self.assertEqual(calls[0]["function"]["name"], "bash")
        _, calls, _ = em.parse_tool_calls('<tool_call>{"name":"bash","arguments":"{\\"command\\":\\"pwd\\"}"}</tool_call>')
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"command": "pwd"})

    def test_parse_multiline_code_edit(self):
        # Models often put raw newlines and tabs inside JSON strings when editing code.
        t = ('Fixing it.\n<tool_call>\n{"name": "edit", "arguments": {"filePath": "src/app.py", '
             '"oldString": "def f():\n\treturn 1", "newString": "def f():\n\t# say \\"hi\\"\n\treturn 2"}}\n</tool_call>')
        _, calls, errs = em.parse_tool_calls(t)
        self.assertEqual(errs, [])
        args = json.loads(calls[0]["function"]["arguments"])
        self.assertEqual(args["oldString"], "def f():\n\treturn 1")
        self.assertEqual(args["newString"], 'def f():\n\t# say "hi"\n\treturn 2')

    def test_parse_garbage_returns_text(self):
        t = "hi <tool_call>not json</tool_call>"
        vis, calls, errs = em.parse_tool_calls(t)
        self.assertEqual((vis, calls, len(errs)), (t, [], 1))

    def test_history_rewrite(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "do it"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"command":"ls"}'}},
                {"id": "c2", "type": "function", "function": {"name": "bash", "arguments": '{"command":"pwd"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "a.txt"},
            {"role": "tool", "tool_call_id": "c2", "content": "/home"},
        ]
        new = em.rewrite_request({"model": "m", "messages": msgs, "tools": TOOLS, "tool_choice": "auto"}, Config(tool_primer=False))
        self.assertNotIn("tools", new)
        self.assertNotIn("tool_choice", new)
        roles = [m["role"] for m in new["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        self.assertTrue(new["messages"][0]["content"].startswith("sys\n\n# Tool protocol"))
        self.assertIn('<tool_result name="bash" id="c1">\na.txt', new["messages"][3]["content"])
        self.assertIn('"command": "pwd"', new["messages"][2]["content"])

    def test_placement(self):
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "fix the bug"}]
        both = em.rewrite_request({"messages": msgs, "tools": TOOLS}, Config(tool_primer=False))
        self.assertIn("# Tool protocol", both["messages"][0]["content"])
        self.assertTrue(both["messages"][1]["content"].startswith("fix the bug"))
        self.assertIn("Tool protocol reminder", both["messages"][1]["content"])
        user = em.rewrite_request({"messages": msgs, "tools": TOOLS}, Config(tool_placement="user", tool_primer=False))
        self.assertEqual(user["messages"][0]["content"], "sys")
        self.assertTrue(user["messages"][1]["content"].startswith("# Tool protocol"))
        self.assertIn("fix the bug", user["messages"][1]["content"])
        system = em.rewrite_request({"messages": msgs, "tools": TOOLS}, Config(tool_placement="system", tool_primer=False))
        self.assertEqual(system["messages"][1]["content"], "fix the bug")

    def test_native_mode_keeps_tools_trimmed(self):
        body = {"messages": [{"role": "user", "content": "hi"}], "tools": TOOLS, "tool_choice": "auto"}
        new = em.rewrite_request(body, Config(tool_mode="native"))
        self.assertEqual(new["tool_choice"], "auto")
        self.assertEqual(new["messages"], body["messages"])
        self.assertEqual([t["function"]["name"] for t in new["tools"]], ["bash", "edit"])
        self.assertLess(len(json.dumps(new["tools"])), len(json.dumps(TOOLS)) / 2)
        self.assertEqual(new["tools"][0]["function"]["parameters"]["required"], ["command"])

    def test_rules_injected(self):
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
        cfg = Config(rules=["Keep formatting."], tool_primer=False)
        with_tools = em.rewrite_request({"messages": msgs, "tools": TOOLS}, cfg)
        self.assertIn("- Keep formatting.", with_tools["messages"][0]["content"])
        no_tools = em.rewrite_request({"messages": msgs}, cfg)
        self.assertIn("- Keep formatting.", no_tools["messages"][0]["content"])
        native = em.rewrite_request({"messages": msgs, "tools": TOOLS}, Config(rules=["Keep formatting."], tool_mode="native"))
        self.assertIn("- Keep formatting.", native["messages"][0]["content"])
        self.assertEqual(msgs[0]["content"], "sys")  # input not mutated

    def test_example_config_rules_and_rules_file(self):
        import os, tempfile
        from etproxy.config import load_file
        c = Config(); load_file(c, "proxy.example.jsonc")
        self.assertTrue(any("formatting" in r for r in c.rules))
        d = tempfile.mkdtemp()
        open(os.path.join(d, "rules.txt"), "w").write("# my rules\n- No reformatting\nTabs stay tabs\n")
        open(os.path.join(d, "p.jsonc"), "w").write('{"rulesFile": "rules.txt"}')
        c = Config(); load_file(c, os.path.join(d, "p.jsonc"))
        self.assertEqual(c.rules, ["No reformatting", "Tabs stay tabs"])

    def test_partial_suffix(self):
        self.assertEqual(em.partial_tag_suffix("hello <tool_"), 6)
        self.assertEqual(em.partial_tag_suffix("hello"), 0)

    def test_jsonc(self):
        s = '{ // c\n "a": "http://x", /* b */ "b": [1,2,], }'
        self.assertEqual(json.loads(_strip_jsonc(s)), {"a": "http://x", "b": [1, 2]})


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = start(ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream))
        cfg = Config(port=0, upstream_url=f"http://127.0.0.1:{cls.up.server_address[1]}/v1", retry_refusals=0, tool_mode="emulate")
        cls.px = start(make_server(cfg))
        rcfg = Config(port=0, upstream_url=cfg.upstream_url, tool_mode="emulate")
        cls.px_retry = start(make_server(rcfg))
        cls.url_retry = f"http://127.0.0.1:{cls.px_retry.server_address[1]}/v1/chat/completions"
        cls.url = f"http://127.0.0.1:{cls.px.server_address[1]}/v1/chat/completions"

    @classmethod
    def tearDownClass(cls):
        cls.px.shutdown(); cls.px_retry.shutdown(); cls.up.shutdown()

    def post(self, body, url=None):
        req = urllib.request.Request(url or self.url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer k"})
        with urllib.request.urlopen(req) as r:
            return r.read().decode()

    def sse(self, raw):
        out = []
        for line in raw.splitlines():
            if line.startswith("data: ") and line[6:] != "[DONE]":
                out.append(json.loads(line[6:]))
        return out

    def body(self, stream):
        return {"model": "m", "stream": stream, "tools": TOOLS,
                "messages": [{"role": "user", "content": "list files"}]}

    def test_non_stream_tool_call(self):
        FakeUpstream.reply_text = 'Sure.\n<tool_call>\n{"name":"bash","arguments":{"command":"ls"}}\n</tool_call>'
        resp = json.loads(self.post(self.body(False)))
        ch = resp["choices"][0]
        self.assertEqual(ch["finish_reason"], "tool_calls")
        self.assertEqual(ch["message"]["content"], "Sure.")
        self.assertEqual(ch["message"]["tool_calls"][0]["function"]["name"], "bash")
        self.assertNotIn("tools", FakeUpstream.last_body)

    def test_stream_tool_call(self):
        FakeUpstream.reply_text = 'Sure, listing.\n<tool_call>\n{"name":"bash","arguments":{"command":"ls"}}\n</tool_call>'
        chunks = self.sse(self.post(self.body(True)))
        text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c.get("choices"))
        self.assertEqual(text.strip(), "Sure, listing.")
        self.assertNotIn("<", text)
        tcs = [tc for c in chunks for tc in c["choices"][0]["delta"].get("tool_calls", [])]
        self.assertEqual(len(tcs), 1)
        self.assertEqual(tcs[0]["index"], 0)
        self.assertEqual(json.loads(tcs[0]["function"]["arguments"]), {"command": "ls"})
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(chunks[-1]["usage"]["total_tokens"], 3)

    def test_stream_plain_text_with_lt(self):
        FakeUpstream.reply_text = "a < b and <tool is not a call"
        chunks = self.sse(self.post(self.body(True)))
        text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks)
        self.assertEqual(text, FakeUpstream.reply_text)
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")

    def test_refusal_is_retried(self):
        FakeUpstream.reply_queue = [
            "I'm sorry, but the code and git repository are not attached to this conversation.",
            '<tool_call>{"name":"bash","arguments":{"command":"git status"}}</tool_call>',
        ]
        chunks = self.sse(self.post(self.body(True), self.url_retry))
        tcs = [tc for c in chunks for tc in c["choices"][0]["delta"].get("tool_calls", [])]
        self.assertEqual(tcs[0]["function"]["name"], "bash")
        last = FakeUpstream.last_body["messages"]
        self.assertIn("not attached", last[-2]["content"])
        self.assertIn("Nothing needs to be attached", last[-1]["content"])

    def test_refusal_detection(self):
        self.assertTrue(em.looks_like_refusal("I don't have access to your files."))
        self.assertTrue(em.looks_like_refusal("Code and git is not attached."))
        self.assertFalse(em.looks_like_refusal("Here is the fix for the bug."))
        self.assertFalse(em.looks_like_refusal('not attached <tool_call>{"name":"x"}</tool_call>'))

    def test_no_tools_passthrough(self):
        FakeUpstream.reply_text = "hello <tool_call>{\"name\":\"x\"}</tool_call>"
        b = {"model": "m", "stream": False, "messages": [{"role": "user", "content": "hi"}]}
        resp = json.loads(self.post(b))
        self.assertEqual(resp["choices"][0]["message"]["content"], FakeUpstream.reply_text)


if __name__ == "__main__":
    unittest.main()


class ErrorHandling(unittest.TestCase):
    def test_dns_failure_is_explained(self):
        import urllib.error
        from etproxy.server import Handler  # noqa: F401
        cfg = Config(port=0, upstream_url="http://no-such-host.invalid/v1")
        px = start(make_server(cfg))
        try:
            url = f"http://127.0.0.1:{px.server_address[1]}/v1/chat/completions"
            req = urllib.request.Request(url, data=b'{"messages":[]}', headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req)
            self.assertEqual(ctx.exception.code, 502)
            self.assertIn("can't find the host 'no-such-host.invalid'", ctx.exception.read().decode())
        finally:
            px.shutdown()

    def test_client_reset_is_quiet(self):
        import socket
        cfg = Config(port=0, upstream_url="http://127.0.0.1:9/v1")
        px = start(make_server(cfg))
        try:
            with self.assertNoLogs("etproxy", level="WARNING"):
                for _ in range(3):
                    s = socket.create_connection(px.server_address)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
                    s.send(b"GET /hea")
                    s.close()  # RST mid-request
                import time; time.sleep(0.3)
        finally:
            px.shutdown()

    def test_tls_on_http_port_is_explained(self):
        import socket
        cfg = Config(port=0, upstream_url="http://127.0.0.1:9/v1")
        px = start(make_server(cfg))
        try:
            with self.assertLogs("etproxy", level="WARNING") as logs:
                s = socket.create_connection(px.server_address)
                s.send(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03\r\n\r\n")
                s.recv(1000); s.close()
            self.assertIn("must start with http://", "\n".join(logs.output))
        finally:
            px.shutdown()

    def test_placeholder_url_not_rejected(self):
        from etproxy.config import load
        cfg = load(["--upstream-url", "https://YOUR-GENAI-MIL-ENDPOINT/v1"])
        self.assertIn("--upstream-url", cfg.upstream_url_source)


class ConfigLoading(unittest.TestCase):
    def test_real_url_with_bom_and_source(self):
        import os, tempfile
        from etproxy.config import load
        d = tempfile.mkdtemp()
        path = os.path.join(d, "proxy.jsonc")
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write('{ "upstream": { "baseURL": "https://your-team.example.mil/api/v1" } }')
        old = os.environ.pop("ETP_UPSTREAM_URL", None)
        try:
            cfg = load(["-c", path])
            self.assertEqual(cfg.upstream_url, "https://your-team.example.mil/api/v1")
            self.assertIn(path, cfg.upstream_url_source)
        finally:
            if old is not None:
                os.environ["ETP_UPSTREAM_URL"] = old

    def test_env_overrides_file_and_is_named(self):
        import os
        from etproxy.config import load
        os.environ["ETP_UPSTREAM_URL"] = "https://env.example.mil/v1"
        try:
            cfg = load(["--host", "127.0.0.1"])
        finally:
            del os.environ["ETP_UPSTREAM_URL"]
        self.assertEqual(cfg.upstream_url, "https://env.example.mil/v1")
        self.assertIn("ETP_UPSTREAM_URL environment variable", cfg.upstream_url_source)

    def test_windows_saved_example_with_real_url(self):
        # The shipped example, edited like on Windows: real https URL, CRLF, UTF-8 BOM.
        import os, tempfile
        from etproxy.config import load
        text = open("proxy.example.jsonc", encoding="utf-8").read()
        text = text.replace("https://YOUR-GENAI-MIL-ENDPOINT/v1", "https://api.genai.example.mil/v1")
        path = os.path.join(tempfile.mkdtemp(), "proxy.jsonc")
        with open(path, "wb") as f:
            f.write(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode())
        cfg = load(["-c", path])
        self.assertEqual(cfg.upstream_url, "https://api.genai.example.mil/v1")
        self.assertEqual(cfg.desc_chars, 300)

    def test_notepad_txt_file_is_flagged(self):
        import io, os, tempfile, contextlib
        from etproxy.config import load
        d = tempfile.mkdtemp(); cwd = os.getcwd()
        open(os.path.join(d, "proxy.jsonc.txt"), "w").write("{}")
        err = io.StringIO()
        try:
            os.chdir(d)
            with contextlib.redirect_stderr(err):
                load(["--upstream-url", "https://x.example.mil/v1"])
        finally:
            os.chdir(cwd)
        self.assertIn("proxy.jsonc.txt", err.getvalue())

    def test_proxy_json_accepted(self):
        import io, os, tempfile, contextlib
        from etproxy.config import load
        d = tempfile.mkdtemp(); cwd = os.getcwd()
        open(os.path.join(d, "proxy.json"), "w").write('{"upstream": {"baseURL": "https://j.example.mil/v1"}}')
        err = io.StringIO()
        try:
            os.chdir(d)
            with contextlib.redirect_stderr(err):
                self.assertEqual(load([]).upstream_url, "https://j.example.mil/v1")
                self.assertEqual(load(["-c", "proxy.jsonc"]).upstream_url, "https://j.example.mil/v1")
                open("proxy.jsonc", "w").write('{"upstream": {"baseURL": "https://YOUR-GENAI-MIL-ENDPOINT/v1"}}')
                load(["-c", "proxy.jsonc"])
        finally:
            os.chdir(cwd)
        self.assertIn("proxy.json", err.getvalue())
        self.assertIn("Keep just one settings file", err.getvalue())


class NoStreamUpstream(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("stream"):
            data = b'{"error": "endpoint not found"}'
            self.send_response(404)
        else:
            data = json.dumps({"id": "x", "model": "m", "choices": [{"index": 0, "message": {
                "role": "assistant", "content": "hello"}, "finish_reason": "stop"}]}).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class StreamFallback(unittest.TestCase):
    def test_falls_back_to_non_stream_and_explains(self):
        up = start(ThreadingHTTPServer(("127.0.0.1", 0), NoStreamUpstream))
        cfg = Config(port=0, upstream_url=f"http://127.0.0.1:{up.server_address[1]}/v1", tool_mode="native")
        px = start(make_server(cfg))
        try:
            url = f"http://127.0.0.1:{px.server_address[1]}/v1/chat/completions"
            body = {"model": "m", "stream": True, "tools": TOOLS, "messages": [{"role": "user", "content": "hi"}]}
            req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            with self.assertLogs("etproxy", level="WARNING") as logs:
                with urllib.request.urlopen(req) as r:
                    raw = r.read().decode()
            self.assertIn('"content": "hello"', raw)
            out = "\n".join(logs.output)
            self.assertIn("HTTP 404 for POST http://127.0.0.1", out)
            self.assertIn("stream=true, 2 native tools", out)
            self.assertIn("retrying without streaming", out)
            self.assertFalse(cfg.upstream_stream)
        finally:
            px.shutdown(); up.shutdown()


class ContextMode(unittest.TestCase):
    """Simulates opencode talking to the proxy in context mode, with a scripted model."""

    def setUp(self):
        import tempfile, os
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "src"))
        with open(os.path.join(self.root, "src", "app.py"), "w", newline="") as f:
            f.write("def add(a, b):\r\n    return a - b\r\n\r\n\r\nprint(add(1, 2))\r\n")
        with open(os.path.join(self.root, "src", "util.py"), "w") as f:
            f.write("X = 1\n")
        with open(os.path.join(self.root, "old.txt"), "w") as f:
            f.write("bye\n")
        self.up = start(ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream))
        cfg = Config(port=0, upstream_url=f"http://127.0.0.1:{self.up.server_address[1]}/v1", tool_mode="context",
                     rules=["Keep formatting."])
        self.px = start(make_server(cfg))
        self.url = f"http://127.0.0.1:{self.px.server_address[1]}/v1/chat/completions"
        self.tools = [{"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {}}}}
                      for n in ("read", "edit", "write", "bash", "glob")]

    def tearDown(self):
        self.px.shutdown(); self.up.shutdown()

    def ask(self, messages, stream=False):
        body = {"model": "m", "stream": stream, "tools": self.tools, "messages": messages}
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())["choices"][0]

    def test_full_edit_cycle(self):
        import os
        FakeUpstream.reply_queue = [
            "NEED: src/app.py",
            "The add function subtracts. Fixing it, adding a helper, and removing old.txt.\n\n"
            "src/app.py\n<<<<<<< SEARCH\ndef add(a, b):\n    return a - b\n=======\ndef add(a, b):\n    return a + b\n>>>>>>> REPLACE\n\n"
            "src/new_helper.py\n<<<<<<< SEARCH\n=======\ndef helper():\n    return 42\n>>>>>>> REPLACE\n\n"
            "DELETE: old.txt\n",
        ]
        msgs = [{"role": "system", "content": f"You are opencode.\nWorking directory: {self.root}\nUse tools."},
                {"role": "user", "content": "fix the add bug"}]
        ch = self.ask(msgs)
        # The model saw files as plain text and no tool vocabulary.
        sent = FakeUpstream.last_body
        self.assertNotIn("tools", sent)
        joined = json.dumps(sent["messages"])
        self.assertIn("src/app.py", joined)
        self.assertIn("return a - b", joined)
        self.assertIn("Keep formatting.", joined)
        self.assertNotIn("Use tools.", joined)
        # First opencode is asked to read the existing file it will edit.
        self.assertEqual(ch["finish_reason"], "tool_calls")
        calls = ch["message"]["tool_calls"]
        self.assertEqual([c["function"]["name"] for c in calls], ["read"])
        self.assertIn("The add function subtracts", ch["message"]["content"])
        msgs += [ch["message"], {"role": "tool", "tool_call_id": calls[0]["id"], "content": "<file>...</file>"}]
        # Then the edits, without another model call.
        FakeUpstream.reply_queue = ["SHOULD NOT BE USED"]
        ch = self.ask(msgs, stream=False)
        names = [c["function"]["name"] for c in ch["message"]["tool_calls"]]
        self.assertEqual(names, ["edit", "write", "bash"])
        edit = json.loads(ch["message"]["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(edit["filePath"], os.path.join(self.root, "src", "app.py"))
        self.assertEqual(edit["oldString"], "def add(a, b):\r\n    return a - b")  # matched the CRLF file
        self.assertEqual(edit["newString"], "def add(a, b):\r\n    return a + b")
        write = json.loads(ch["message"]["tool_calls"][1]["function"]["arguments"])
        self.assertEqual(write["content"], "def helper():\n    return 42\n")
        bash = json.loads(ch["message"]["tool_calls"][2]["function"]["arguments"])
        self.assertEqual(bash["command"], 'rm "old.txt"')
        self.assertEqual(FakeUpstream.reply_queue, ["SHOULD NOT BE USED"])
        # Results come back fine: finish without a model call.
        msgs += [ch["message"]] + [{"role": "tool", "tool_call_id": c["id"], "content": "Edit applied successfully."}
                                   for c in ch["message"]["tool_calls"]]
        ch = self.ask(msgs)
        self.assertEqual(ch["finish_reason"], "stop")
        self.assertIn("Applied 3 change(s)", ch["message"]["content"])
        FakeUpstream.reply_queue = []
        # Next user turn: history is rendered as plain text, no tool calls.
        msgs += [ch["message"], {"role": "user", "content": "thanks"}]
        FakeUpstream.reply_text = "You're welcome."
        ch = self.ask(msgs, stream=True) if False else self.ask(msgs)
        sent = json.dumps(FakeUpstream.last_body["messages"])
        self.assertIn("<<<<<<< SEARCH", sent)
        self.assertIn("DELETE: old.txt", sent)
        self.assertNotIn("tool_call", sent)
        self.assertEqual(ch["message"]["content"], "You're welcome.")

    def test_bad_search_is_sent_back_to_model(self):
        FakeUpstream.reply_queue = [
            "src/util.py\n<<<<<<< SEARCH\nY = 2\n=======\nY = 3\n>>>>>>> REPLACE",
            "src/util.py\n<<<<<<< SEARCH\nX = 1\n=======\nX = 2\n>>>>>>> REPLACE",
        ]
        msgs = [{"role": "system", "content": f"Working directory: {self.root}"},
                {"role": "user", "content": "bump X in util.py"}]
        ch = self.ask(msgs)
        self.assertIn("SEARCH text was not found", json.dumps(FakeUpstream.last_body["messages"]))
        self.assertEqual(ch["message"]["tool_calls"][0]["function"]["name"], "read")

    def test_contents_sent_without_exact_mention(self):
        from etproxy import context_mode as cm
        files = cm.list_files(self.root, 100)
        self.assertEqual(cm.mentioned_files("look at src\\util.py please", files), ["src/util.py"])
        self.assertIn("src/util.py", cm.mentioned_files("the util module is wrong", files))
        # No file named at all: small files are still sent (auto include).
        FakeUpstream.reply_queue = ["Looks fine."]
        self.ask([{"role": "system", "content": f"Working directory: {self.root}"},
                  {"role": "user", "content": "review my code"}])
        sent = json.dumps(FakeUpstream.last_body["messages"])
        self.assertIn("return a - b", sent)
        self.assertIn("X = 1", sent)

    def test_model_mentioning_unseen_file_triggers_fetch(self):
        import os
        cfg = self.px.RequestHandlerClass.cfg
        cfg.context_auto = False
        with open(os.path.join(self.root, "src", "deep.py"), "w") as f:
            f.write("SECRET_VALUE = 7\n")
        FakeUpstream.reply_queue = ["I would need to see src/deep.py to answer.", "It is 7."]
        try:
            ch = self.ask([{"role": "system", "content": f"Working directory: {self.root}"},
                           {"role": "user", "content": "what is the value?"}])
        finally:
            cfg.context_auto = True
        self.assertIn("SECRET_VALUE = 7", json.dumps(FakeUpstream.last_body["messages"]))
        self.assertEqual(ch["message"]["content"], "It is 7.")

    def test_grep_list_and_line_ranges(self):
        FakeUpstream.reply_queue = [
            "GREP: return a\nLIST: src\nNEED: src/app.py:5-5",
            "src/app.py\n<<<<<<< SEARCH\n    return a - b\n=======\n    return a + b\n>>>>>>> REPLACE",
        ]
        ch = self.ask([{"role": "system", "content": f"Working directory: {self.root}"},
                       {"role": "user", "content": "fix the math"}])
        note = FakeUpstream.last_body["messages"][-1]["content"]
        self.assertIn("src/app.py:2: return a - b", note)
        self.assertIn("LIST src:\napp.py\nutil.py", note)
        self.assertIn("src/app.py lines 5-5 of 5:\n```\nprint(add(1, 2))", note)
        self.assertEqual(ch["message"]["tool_calls"][0]["function"]["name"], "read")

    def test_history_drops_refusals_and_reminders(self):
        from etproxy import context_mode as cm
        h = cm.render_history([
            {"role": "system", "content": "You are an agent with tools."},
            {"role": "user", "content": "fix app.py<system-reminder>use the todo tool</system-reminder>"},
            {"role": "assistant", "content": "I'm sorry, the code and git repository are not attached."},
            {"role": "user", "content": "try again"},
        ], self.root)
        self.assertEqual(h, [{"role": "user", "content": "fix app.py\n\ntry again"}])

    def test_plain_answer_and_missing_workspace(self):
        FakeUpstream.reply_queue = ["It is a calculator."]
        ch = self.ask([{"role": "system", "content": f"Working directory: {self.root}"},
                       {"role": "user", "content": "what does this project do?"}])
        self.assertEqual((ch["finish_reason"], ch["message"]["content"]), ("stop", "It is a calculator."))
        ch = self.ask([{"role": "user", "content": "hi"}])
        self.assertIn("workspace", ch["message"]["content"])


class Defaults(unittest.TestCase):
    def test_context_is_default_in_code_and_example(self):
        from etproxy.config import load_file
        self.assertEqual(Config().tool_mode, "context")
        c = Config(tool_mode="emulate"); load_file(c, "proxy.example.jsonc")
        self.assertEqual(c.tool_mode, "context")

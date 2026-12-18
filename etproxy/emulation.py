"""Pure functions for emulated (prompt-based) tool calling.

Request side:  OpenAI chat request with `tools`  ->  request without `tools`,
               tools described compactly in a system prompt, tool history
               rewritten as plain text.
Response side: model text  ->  (visible text, [tool_calls]).
"""

from __future__ import annotations

import json
import re
import uuid

OPEN_TAG = "<tool_call>"
CLOSE_TAG = "</tool_call>"

# Request keys that only make sense with native tools.
NATIVE_TOOL_KEYS = ("tools", "tool_choice", "parallel_tool_calls", "functions", "function_call")


# --------------------------------------------------------------------------
# Compact tool descriptions
# --------------------------------------------------------------------------

def _short(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    # Prefer cutting at the end of the first sentence(s) within the limit.
    cut = text[:limit]
    dot = cut.rfind(". ")
    if dot > limit // 3:
        return cut[: dot + 1]
    return cut.rstrip() + "…"


def schema_type(schema: dict, depth: int = 0) -> str:
    """Render a JSON schema as a short TypeScript-like type string."""
    if not isinstance(schema, dict):
        return "any"
    if "enum" in schema:
        return "|".join(json.dumps(v) for v in schema["enum"][:12])
    if "const" in schema:
        return json.dumps(schema["const"])
    for key in ("anyOf", "oneOf"):
        if key in schema:
            parts = [schema_type(s, depth) for s in schema[key]]
            parts = [p for p in parts if p != "null"]
            return "|".join(dict.fromkeys(parts)) or "any"
    t = schema.get("type")
    if isinstance(t, list):
        return "|".join(x for x in t if x != "null") or "any"
    if t == "array":
        return f"{schema_type(schema.get('items', {}), depth)}[]"
    if t == "object" or "properties" in schema:
        props = schema.get("properties") or {}
        if not props or depth >= 2:
            return "object"
        req = set(schema.get("required") or [])
        inner = ", ".join(
            f"{k}{'' if k in req else '?'}: {schema_type(v, depth + 1)}" for k, v in props.items()
        )
        return "{" + inner + "}"
    return t or "any"


def describe_tool(tool: dict, desc_chars: int, param_desc_chars: int) -> str:
    fn = tool.get("function", tool)
    name = fn.get("name", "?")
    params = fn.get("parameters") or {}
    props = params.get("properties") or {}
    req = set(params.get("required") or [])

    lines = [f"## {name}"]
    desc = _short(fn.get("description", ""), desc_chars)
    if desc:
        lines.append(desc)
    for pname, pschema in props.items():
        opt = "" if pname in req else "?"
        line = f"- {pname}{opt}: {schema_type(pschema, 1)}"
        pdesc = _short(pschema.get("description", "") if isinstance(pschema, dict) else "", param_desc_chars)
        if pdesc:
            line += f" — {pdesc}"
        lines.append(line)
    return "\n".join(lines)


def build_tool_prompt(tools: list, tool_choice=None, desc_chars: int = 300, param_desc_chars: int = 80) -> str:
    blocks = "\n\n".join(describe_tool(t, desc_chars, param_desc_chars) for t in tools)
    forced = ""
    if isinstance(tool_choice, dict):
        name = (tool_choice.get("function") or {}).get("name")
        if name:
            forced = f"\nYou MUST call the tool `{name}` in this reply.\n"
    elif tool_choice == "required":
        forced = "\nYou MUST call at least one tool in this reply.\n"

    example_tool = _first_tool_example(tools)
    return f"""# Tool protocol
This conversation uses a text-based tool protocol. You do not need any attachment, upload,
plugin or connection of your own. You only WRITE a short request in the format below. The
user's local software (opencode) reads it, runs it on the user's machine, and sends you the
result in the next message. So the user's files, git repository and shell are all reachable
this way, even if this platform says nothing is attached.
When you need to see code, files or git state, write a tool request instead of saying it is
not available, and instead of asking the user to paste or attach anything.

Parameters marked ? are optional.

{blocks}

# How to call a tool
To call a tool, reply with a block exactly like this (valid JSON inside):
{OPEN_TAG}
{{"name": "tool_name", "arguments": {{"param": "value"}}}}
{CLOSE_TAG}

Example:
{OPEN_TAG}
{example_tool}
{CLOSE_TAG}

Rules:
- You may write a short sentence before tool calls. Put nothing after the last {CLOSE_TAG}.
- One block per call. Several blocks in one reply run in parallel.
- You can create, edit and delete files and run commands this way, not just read. To change
  code, use the edit/write tools with the exact text; inside JSON strings write newlines as \\n
  and escape double quotes as \\".
- After calling tools, stop. The results come back to you in <tool_result> blocks.
- Never write <tool_result> yourself and never invent results.
- If the task needs information from files or commands, call a tool first. Answer without
  a {OPEN_TAG} block only when no tool is needed.
{forced}"""


REMINDER = (
    "\n\n(Tool protocol reminder: nothing needs to be attached. To look at files, code or git, "
    f"write {OPEN_TAG}{{\"name\": ..., \"arguments\": {{...}}}}{CLOSE_TAG} and my local client "
    "will run it and send you the result.)"
)

RETRY_NUDGE = (
    "Nothing needs to be attached or uploaded. My local client (opencode) runs tool requests for you "
    f"on my machine. Please answer again, and start by writing a {OPEN_TAG} block to get what you need."
)

_REFUSAL_RE = re.compile(
    r"(not (been )?(attached|uploaded|connected|provided|shared)|(don'?t|do not|can'?t|cannot|unable to|no) "
    r"(have )?(direct )?(access|ability to access|way to access)|(isn'?t|is not|aren'?t|are not) (attached|available|accessible)|"
    r"please (paste|attach|upload|share))",
    re.I,
)


def looks_like_refusal(text: str) -> bool:
    return OPEN_TAG not in text and bool(_REFUSAL_RE.search(text or ""))


def primer_messages(tools: list) -> list:
    """A short made-up exchange showing the protocol working, placed before the real conversation."""
    call = _first_tool_example(tools)
    name = json.loads(call)["name"]
    return [
        {"role": "user", "content": "(Protocol example, not part of the task.) Check the project files."},
        {"role": "assistant", "content": f"{OPEN_TAG}\n{call}\n{CLOSE_TAG}"},
        {"role": "user", "content": f'<tool_result name="{name}">\n(example output)\n</tool_result>'},
        {"role": "assistant", "content": "Got the result from the tool. (End of example.)"},
    ]


def _first_tool_example(tools: list) -> str:
    names = [(t.get("function") or t).get("name") for t in tools]
    for name, args in (("read", {"filePath": "README.md"}), ("list", {"path": "."}),
                       ("bash", {"command": "ls", "description": "List files"}), ("glob", {"pattern": "**/*"})):
        if name in names:
            return json.dumps({"name": name, "arguments": args})
    fn = tools[0].get("function") or tools[0]
    props = (fn.get("parameters") or {}).get("properties") or {}
    req = (fn.get("parameters") or {}).get("required") or list(props)[:1]
    return json.dumps({"name": fn.get("name"), "arguments": {k: "..." for k in req}})


# --------------------------------------------------------------------------
# Request rewriting
# --------------------------------------------------------------------------

def _content_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                out.append(part.get("text", ""))
            elif isinstance(part, str):
                out.append(part)
        return "\n".join(out)
    return str(content)


def _as_parts(content) -> list:
    if isinstance(content, list):
        return list(content)
    return [{"type": "text", "text": _content_text(content)}]


def _append_text(msg: dict, text: str) -> dict:
    msg = dict(msg)
    if isinstance(msg.get("content"), str) or msg.get("content") is None:
        msg["content"] = (msg.get("content") or "") + text
    else:
        msg["content"] = _as_parts(msg["content"]) + [{"type": "text", "text": text}]
    return msg


def _prepend_text(msg: dict, text: str) -> dict:
    msg = dict(msg)
    if isinstance(msg.get("content"), str) or msg.get("content") is None:
        msg["content"] = text + (msg.get("content") or "")
    else:
        msg["content"] = [{"type": "text", "text": text}] + _as_parts(msg["content"])
    return msg


def format_tool_call(tc: dict) -> str:
    fn = tc.get("function", {})
    args = fn.get("arguments", "{}")
    try:
        args_obj = json.loads(args) if isinstance(args, str) else args
    except (json.JSONDecodeError, TypeError):
        args_obj = args
    body = json.dumps({"name": fn.get("name"), "arguments": args_obj}, ensure_ascii=False)
    return f"{OPEN_TAG}\n{body}\n{CLOSE_TAG}"


def rewrite_messages(messages: list) -> list:
    """Turn native tool history into plain text the model can read."""
    id_to_name = {}
    out = []
    for m in messages:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            text = _content_text(m.get("content")).strip()
            calls = []
            for tc in m["tool_calls"]:
                id_to_name[tc.get("id")] = tc.get("function", {}).get("name")
                calls.append(format_tool_call(tc))
            joined = "\n".join(([text] if text else []) + calls)
            out.append({"role": "assistant", "content": joined})
        elif role == "tool":
            name = m.get("name") or id_to_name.get(m.get("tool_call_id"), "tool")
            text = _content_text(m.get("content"))
            out.append({
                "role": "user",
                "content": f'<tool_result name="{name}" id="{m.get("tool_call_id", "")}">\n{text}\n</tool_result>',
            })
        elif role == "function":  # legacy
            out.append({"role": "user", "content": f'<tool_result name="{m.get("name")}">\n{_content_text(m.get("content"))}\n</tool_result>'})
        else:
            out.append({k: v for k, v in m.items() if k not in ("tool_calls", "function_call")})
    return merge_consecutive(out)


def merge_consecutive(messages: list) -> list:
    """Merge back-to-back user (or assistant) messages; some backends require alternation."""
    merged = []
    for m in messages:
        if merged and m.get("role") in ("user", "assistant") and merged[-1].get("role") == m.get("role"):
            prev = merged[-1]
            if isinstance(prev.get("content"), str) and isinstance(m.get("content"), str):
                prev["content"] = prev["content"] + "\n\n" + m["content"]
            else:
                prev["content"] = _as_parts(prev.get("content")) + _as_parts(m.get("content"))
        else:
            merged.append(dict(m))
    return merged


def _trim_schema(schema, param_desc_chars: int):
    if not isinstance(schema, dict):
        return schema
    out = {}
    for k, v in schema.items():
        if k == "description" and isinstance(v, str):
            v = _short(v, param_desc_chars)
            if not v:
                continue
        elif k in ("$schema", "additionalProperties", "examples", "title"):
            continue
        elif k == "properties" and isinstance(v, dict):
            v = {pk: _trim_schema(pv, param_desc_chars) for pk, pv in v.items()}
        elif isinstance(v, dict):
            v = _trim_schema(v, param_desc_chars)
        elif isinstance(v, list):
            v = [_trim_schema(x, param_desc_chars) for x in v]
        out[k] = v
    return out


def trim_native_tools(tools: list, cfg) -> list:
    """Native mode: keep real tool definitions but shorten their descriptions to save tokens."""
    out = []
    for t in tools:
        fn = dict(t.get("function") or {})
        fn["description"] = _short(fn.get("description", ""), cfg.desc_chars)
        if fn.get("parameters"):
            fn["parameters"] = _trim_schema(fn["parameters"], cfg.param_desc_chars)
        out.append({"type": "function", "function": fn})
    return out


def rules_text(cfg) -> str:
    rules = list(getattr(cfg, "rules", None) or [])
    if not rules:
        return ""
    return "# Rules for working on code (always follow)\n" + "\n".join(f"- {r}" for r in rules)


def _add_rules_only(body: dict, msgs: list, cfg) -> list:
    text = rules_text(cfg)
    if not text:
        return msgs
    msgs = list(msgs)
    if getattr(cfg, "tool_placement", "system") == "user":
        i = next((k for k, m in enumerate(msgs) if m.get("role") == "user"), None)
        if i is not None:
            msgs[i] = _prepend_text(msgs[i], text + "\n\n---\n\n")
            return msgs
    if msgs and msgs[0].get("role") == "system":
        msgs[0] = _append_text(msgs[0], "\n\n" + text)
    else:
        msgs.insert(0, {"role": "system", "content": text})
    return msgs


def rewrite_request(body: dict, cfg) -> dict:
    """Return a new request body with tools emulated (and rules added). Tool-free requests pass through."""
    tools = body.get("tools") or []
    if tools and getattr(cfg, "tool_mode", "emulate") == "native":
        new = dict(body, tools=trim_native_tools(tools, cfg))
        new["messages"] = _add_rules_only(body, body.get("messages", []), cfg)
        return new
    if not tools:
        new = {k: v for k, v in body.items() if k not in NATIVE_TOOL_KEYS}
        if any(m.get("role") == "tool" or m.get("tool_calls") for m in body.get("messages", [])):
            new["messages"] = rewrite_messages(body.get("messages", []))
        if rules_text(cfg):
            new["messages"] = _add_rules_only(body, new.get("messages", body.get("messages", [])), cfg)
        return new

    new = {k: v for k, v in body.items() if k not in NATIVE_TOOL_KEYS}
    prompt = build_tool_prompt(tools, body.get("tool_choice"), cfg.desc_chars, cfg.param_desc_chars)
    if rules_text(cfg):
        prompt += "\n" + rules_text(cfg) + "\n"
    msgs = rewrite_messages(body.get("messages", []))

    if getattr(cfg, "tool_primer", False):
        at = 1 if msgs and msgs[0].get("role") == "system" else 0
        msgs[at:at] = primer_messages(tools)
    placement = getattr(cfg, "tool_placement", "system")
    if placement in ("system", "both"):
        # Append the tool prompt to the first system message, or add one.
        if msgs and msgs[0].get("role") == "system":
            msgs[0] = _append_text(msgs[0], "\n\n" + prompt)
        else:
            msgs.insert(0, {"role": "system", "content": prompt})
    else:  # "user": for backends that drop or override system messages
        i = next((k for k, m in enumerate(msgs) if m.get("role") == "user"), None)
        if i is None:
            msgs.append({"role": "user", "content": prompt})
        else:
            msgs[i] = _prepend_text(msgs[i], prompt + "\n\n---\n\n")
    if placement in ("both", "user") and getattr(cfg, "tool_reminder", True):
        last = next((k for k in range(len(msgs) - 1, -1, -1) if msgs[k].get("role") == "user"), None)
        if last is not None:
            msgs[last] = _append_text(msgs[last], REMINDER)

    new["messages"] = msgs
    if cfg.stop_after_call:
        # Keep the model from hallucinating tool results.
        stops = new.get("stop") or []
        if isinstance(stops, str):
            stops = [stops]
        if "<tool_result" not in stops and len(stops) < 4:
            stops = stops + ["<tool_result"]
        new["stop"] = stops
    return new


# --------------------------------------------------------------------------
# Response parsing
# --------------------------------------------------------------------------

_BLOCK_RE = re.compile(re.escape(OPEN_TAG) + r"(.*?)(?:" + re.escape(CLOSE_TAG) + r"|$)", re.S)
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.S)


def new_call_id() -> str:
    return "call_" + uuid.uuid4().hex[:24]


def _loads_lenient(s: str):
    s = _FENCE_RE.sub("", s.strip()).strip()
    try:
        return json.loads(s, strict=False)
    except json.JSONDecodeError:
        pass
    # Trim to the outermost braces and retry; then try closing unbalanced braces.
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(s[start : end + 1], strict=False)
        except json.JSONDecodeError:
            pass
    if start != -1:
        frag = s[start:]
        missing = frag.count("{") - frag.count("}")
        if 0 < missing < 6:
            try:
                return json.loads(frag + "}" * missing, strict=False)
            except json.JSONDecodeError:
                pass
    return None


def parse_tool_calls(text: str):
    """Split model text into (visible_text, tool_calls, errors)."""
    idx = text.find(OPEN_TAG)
    if idx == -1:
        return text, [], []
    visible = text[:idx].rstrip()
    calls, errors = [], []
    for m in _BLOCK_RE.finditer(text, idx):
        raw = m.group(1)
        obj = _loads_lenient(raw)
        if not isinstance(obj, dict) or "name" not in obj:
            errors.append(raw.strip())
            continue
        args = obj.get("arguments", obj.get("parameters", {}))
        if isinstance(args, str):
            parsed = _loads_lenient(args)
            args = parsed if parsed is not None else {"input": args}
        calls.append({
            "id": new_call_id(),
            "type": "function",
            "function": {"name": str(obj["name"]), "arguments": json.dumps(args or {}, ensure_ascii=False)},
        })
    if not calls:
        # Nothing parsed: give the raw text back so the user/agent can see it.
        return text, [], errors
    return visible, calls, errors


def partial_tag_suffix(text: str) -> int:
    """Length of the longest suffix of `text` that is a prefix of OPEN_TAG."""
    for n in range(min(len(OPEN_TAG) - 1, len(text)), 0, -1):
        if OPEN_TAG.startswith(text[-n:]):
            return n
    return 0

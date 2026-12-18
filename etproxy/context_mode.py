"""Context mode: the model never sees tools.

The proxy reads the project from disk and puts files in the prompt as plain text.
The model answers with plain edit blocks. The proxy turns those into opencode
`read` / `edit` / `write` / `bash` tool calls, so opencode applies every change
(with its usual permission prompts).

Turn flow for one user request:
  1. Build a prompt: instructions + rules + file list + relevant file contents
     + the conversation rendered as plain text.
  2. Ask the model. If it replies with `NEED: path` lines, add those files and ask
     again (a few rounds max, inside the same HTTP request).
  3. Parse edit blocks. Check each SEARCH text against the file on disk; if one does
     not match, show the model the current file and ask it to fix the block.
  4. opencode refuses to edit a file it has not read in the session, so if any edit
     touches an existing file, first return `read` calls for those files and keep the
     edits pending. When opencode sends the read results back, return the edits.
  5. When opencode sends back the results of our edits, answer "Applied ..." without a
     model call, unless something failed or a command ran (then the model sees it).
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import threading
import uuid

from . import emulation as em

ID_PREFIX = "call_ctx"
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", "target",
             ".idea", ".vscode", ".mypy_cache", ".pytest_cache", ".tox", "coverage", ".gradle", "bin", "obj"}
BINARY_EXT = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".gz", ".tar", ".exe", ".dll", ".so",
              ".dylib", ".class", ".jar", ".pyc", ".woff", ".woff2", ".ttf", ".mp3", ".mp4", ".lock", ".bin"}

INSTRUCTIONS = """You are an expert software engineer helping the user with their code.
The user has pasted their file list and the relevant source files into this conversation below.
Work directly from that pasted text. The user's editor applies the changes you write.

HOW TO CHANGE CODE
For each change, write the file path on its own line, then a SEARCH/REPLACE block:

path/to/file.ext
<<<<<<< SEARCH
exact lines currently in the file
=======
the new lines
>>>>>>> REPLACE

- SEARCH must copy the current lines exactly, including indentation, and be long enough to be unique.
- Use several small blocks rather than one huge block. Keep unchanged code out of the blocks.
- To create a new file, use an empty SEARCH section and put the whole file in REPLACE.
- To delete a file, write a line:  DELETE: path/to/file.ext
- To run a shell command (tests, installs, git), write a line:  RUN: the command
- To look things up before answering, reply with only lookup lines, and nothing else.
  You will get the results and can then continue (you can do this several times):
  NEED: path/to/file.ext            (show a whole file)
  NEED: path/to/file.ext:200-320    (show only those lines of a long file)
  GREP: regular expression          (search all files; shows file:line: text)
  LIST: path/to/folder              (list a folder's files)
- To see a command's output (tests, builds, git log), use RUN:. Its output comes back to you.
- Paths are relative to the project root shown below.
- Briefly say what you are changing and why, before the blocks. If no change is needed, just answer.
"""

_BLOCK_RE = re.compile(
    r"(?P<path>[^\n`<>=]*?)[ \t]*\n(?:```[^\n]*\n)?<{5,9} ?SEARCH[^\n]*\n(?P<search>.*?)^={5,9}[ \t]*\n"
    r"(?P<replace>.*?)^>{5,9} ?REPLACE[^\n]*(?:\n```)?",
    re.S | re.M,
)
_NEED_RE = re.compile(r"^\s*NEED:\s*(.+?)\s*$", re.M)
_GREP_RE = re.compile(r"^\s*GREP:\s*(.+?)\s*$", re.M)
_LIST_RE = re.compile(r"^\s*LIST:\s*(.*?)\s*$", re.M)
_RANGE_RE = re.compile(r"^(.*?):(\d+)\s*-\s*(\d+)$")
_DELETE_RE = re.compile(r"^\s*DELETE:\s*(.+?)\s*$", re.M)
_RUN_RE = re.compile(r"^\s*RUN:\s*(.+?)\s*$", re.M)
_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_WORKDIR_RE = re.compile(r"Working directory:\s*(.+)")

_pending_lock = threading.Lock()
_pending: dict[str, dict] = {}     # read-batch call id -> {"calls": [...], "text": str}
_our_edit_ids: set[str] = set()    # ids of edit/write/bash calls we emitted


# --------------------------------------------------------------------------
# Workspace and files
# --------------------------------------------------------------------------

def find_workspace(messages: list, cfg) -> str:
    if getattr(cfg, "workspace", ""):
        return cfg.workspace
    for m in messages:
        if m.get("role") == "system":
            mt = _WORKDIR_RE.search(em._content_text(m.get("content")))
            if mt:
                return mt.group(1).strip().strip("\"'")
    return ""


def list_files(root: str, limit: int) -> list[str]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for f in sorted(filenames):
            if os.path.splitext(f)[1].lower() in BINARY_EXT:
                continue
            out.append(os.path.relpath(os.path.join(dirpath, f), root).replace(os.sep, "/"))
            if len(out) >= limit:
                return out
    return out


def norm_rel(root: str, path: str) -> str:
    path = path.strip().strip("`*'\"").replace("\\", "/")
    if os.path.isabs(path):
        try:
            path = os.path.relpath(path, root).replace(os.sep, "/")
        except ValueError:
            pass
    return path[2:] if path.startswith("./") else path


def abs_path(root: str, rel: str) -> str:
    return os.path.normpath(os.path.join(root, rel))


def read_file(root: str, rel: str):
    try:
        with open(abs_path(root, rel), encoding="utf-8", newline="") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def mentioned_files(text: str, files: list[str]) -> list[str]:
    """Files named in `text` by path, file name, or (if unique) name without extension."""
    hits = []
    low = text.lower().replace("\\", "/")
    by_base, by_stem = {}, {}
    for f in files:
        base = os.path.basename(f).lower()
        by_base.setdefault(base, []).append(f)
        by_stem.setdefault(os.path.splitext(base)[0], []).append(f)
    for f in files:
        if f.lower() in low:
            hits.append(f)
    for base, paths in by_base.items():
        if len(base) > 3 and len(paths) <= 3 and re.search(r"(?<![\w-])" + re.escape(base) + r"(?![\w-])", low):
            hits.extend(p for p in paths if p not in hits)
    for stem, paths in by_stem.items():
        if len(stem) >= 4 and len(paths) == 1 and paths[0] not in hits and \
                re.search(r"(?<![\w./-])" + re.escape(stem) + r"(?![\w./-])", low):
            hits.append(paths[0])
    return hits


# --------------------------------------------------------------------------
# Rendering the conversation as plain text
# --------------------------------------------------------------------------

def _args(tc: dict) -> dict:
    try:
        return json.loads(tc.get("function", {}).get("arguments") or "{}")
    except json.JSONDecodeError:
        return {}


def render_history(messages: list, root: str) -> list:
    """opencode history -> plain user/assistant messages (no tool vocabulary)."""
    calls = {}
    out = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        if role == "assistant":
            parts = [em._content_text(m.get("content")).strip()]
            for tc in m.get("tool_calls") or []:
                name, a = tc.get("function", {}).get("name"), _args(tc)
                calls[tc.get("id")] = (name, a)
                rel = norm_rel(root, a.get("filePath", "")) if a.get("filePath") else ""
                if name == "edit":
                    parts.append(f"{rel}\n<<<<<<< SEARCH\n{a.get('oldString', '')}\n=======\n"
                                 f"{a.get('newString', '')}\n>>>>>>> REPLACE")
                elif name == "write":
                    parts.append(f"{rel}\n<<<<<<< SEARCH\n=======\n{a.get('content', '')}\n>>>>>>> REPLACE")
                elif name == "bash":
                    cmd = a.get("command", "")
                    dm = re.fullmatch(r'rm "(.+)"', cmd)
                    parts.append(f"DELETE: {dm.group(1)}" if dm else f"RUN: {cmd}")
            text = "\n\n".join(p for p in parts if p)
            if text:
                out.append({"role": "assistant", "content": text})
        elif role == "tool":
            name, a = calls.get(m.get("tool_call_id"), (None, {}))
            result = em._content_text(m.get("content"))
            if name == "read":
                continue
            if name in ("edit", "write"):
                rel = norm_rel(root, a.get("filePath", ""))
                note = f"(Change to {rel}: {result.strip()[:500] or 'applied'})"
            elif name == "bash":
                note = f"Output of `{a.get('command', '')}`:\n{result[-6000:]}"
            else:
                note = f"({name} result)\n{result[:4000]}"
            out.append({"role": "user", "content": note})
        else:
            text = _REMINDER_RE.sub("", em._content_text(m.get("content"))).strip()
            if text:
                out.append({"role": "user", "content": text})
    # Drop earlier refusals ("code is not attached") so the model doesn't repeat them.
    out = [m for m in out if not (m["role"] == "assistant" and em.looks_like_refusal(m["content"]))]
    return em.merge_consecutive(out)


def build_context(root: str, history: list, extra: list[str], cfg) -> str:
    files = list_files(root, cfg.context_max_listed)
    recent_text = "\n".join(m["content"] for m in history[-6:] if isinstance(m.get("content"), str))
    wanted, why = [], {}
    def want(f, reason):
        if f not in wanted:
            wanted.append(f)
            why[f] = reason
    for f in extra:
        want(f, "asked for")
    for f in mentioned_files(recent_text, files):
        want(f, "mentioned")
    for pattern in cfg.context_include:
        for f in files:
            if fnmatch.fnmatch(f, pattern):
                want(f, "include")
    if getattr(cfg, "context_auto", True):
        # Fill the rest of the budget with small files, shallow ones first.
        def size(f):
            try:
                return os.path.getsize(abs_path(root, f))
            except OSError:
                return 1 << 30
        used = sum(min(size(f), cfg.context_max_file_chars) for f in wanted)
        for f in sorted(files, key=lambda f: (f.count("/"), size(f))):
            sz = size(f)
            if f in wanted or sz > cfg.context_auto_max_file_chars:
                continue
            if used + sz > cfg.context_max_chars:
                break
            used += sz
            want(f, "auto")

    parts = ["# Files in my project",  "\n".join(files) or "(empty)"]
    budget = cfg.context_max_chars
    shown = []
    for rel in wanted:
        text = read_file(root, rel)
        if text is None:
            parts.append(f"# {rel}\n(file not found or not readable)")
            continue
        if len(text) > cfg.context_max_file_chars:
            text = text[: cfg.context_max_file_chars] + "\n... (rest of file not shown)"
        if len(text) > budget:
            parts.append(f"# {rel}\n(not shown: context budget used up)")
            continue
        budget -= len(text)
        shown.append(f"{rel} ({why.get(rel, '?')})")
        parts.append(f"# {rel}\n```\n{text}\n```")
    return "Here is my code:\n\n" + "\n\n".join(parts), shown


# --------------------------------------------------------------------------
# Parsing the model's reply
# --------------------------------------------------------------------------

def lookup(root: str, item, cfg) -> tuple[str, str | None]:
    """Answer one NEED/GREP/LIST item. Returns (text for the model, whole-file path to add or None)."""
    if isinstance(item, tuple) and item[0] == "GREP":
        try:
            rx = re.compile(item[1])
        except re.error:
            rx = re.compile(re.escape(item[1]))
        hits = []
        for rel in list_files(root, cfg.context_max_listed * 10):
            text = read_file(root, rel)
            if text is None:
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{rel}:{n}: {line.strip()[:200]}")
                    if len(hits) >= 200:
                        break
            if len(hits) >= 200:
                hits.append("... (more matches not shown; narrow the search)")
                break
        return f"GREP {item[1]} results:\n" + ("\n".join(hits) or "(no matches)"), None
    if isinstance(item, tuple) and item[0] == "LIST":
        folder = abs_path(root, item[1])
        if not os.path.isdir(folder):
            return f"LIST {item[1]}: not a folder", None
        names = sorted(n + ("/" if os.path.isdir(os.path.join(folder, n)) else "") for n in os.listdir(folder)
                       if n not in SKIP_DIRS)
        return f"LIST {item[1]}:\n" + "\n".join(names[:500]), None
    m = _RANGE_RE.match(item)
    if m:
        rel, a, b = norm_rel(root, m.group(1)), int(m.group(2)), int(m.group(3))
        text = read_file(root, rel)
        if text is None:
            return f"{rel}: file not found", None
        lines = text.splitlines(keepends=True)
        return f"{rel} lines {a}-{min(b, len(lines))} of {len(lines)}:\n```\n{''.join(lines[a - 1:b])}```", None
    if read_file(root, item) is None:
        return f"{item}: file not found (check the file list)", None
    return "", item


def unseen_mentions(reply: str, root: str, shown: list[str], cfg) -> list[str]:
    """Project files the model talks about but hasn't been shown."""
    files = list_files(root, cfg.context_max_listed)
    seen = {s.split(" (")[0] for s in shown}
    return [f for f in mentioned_files(reply, files) if f not in seen]


def parse_reply(text: str, root: str):
    edits = []
    for m in _BLOCK_RE.finditer(text):
        path = norm_rel(root, m.group("path").strip().splitlines()[-1] if m.group("path").strip() else "")
        search, replace = m.group("search"), m.group("replace")
        edits.append({"path": path, "search": search[:-1] if search.endswith("\n") else search,
                      "replace": replace[:-1] if replace.endswith("\n") else replace})
    deletes = [norm_rel(root, p) for p in _DELETE_RE.findall(text)]
    runs = [c.strip("`") for c in _RUN_RE.findall(text)]
    needs = [norm_rel(root, p) for p in _NEED_RE.findall(text)]
    needs += [("GREP", g.strip("`")) for g in _GREP_RE.findall(text)]
    needs += [("LIST", norm_rel(root, l) or ".") for l in _LIST_RE.findall(text)]
    first = min([m.start() for m in _BLOCK_RE.finditer(text)] +
                [m.start() for r in (_DELETE_RE, _RUN_RE, _NEED_RE, _GREP_RE, _LIST_RE) for m in r.finditer(text)]
                + [len(text)])
    explanation = text[:first].strip()
    # Drop a dangling path line right before the first block.
    if edits and explanation and explanation.splitlines()[-1].strip().replace("\\", "/").endswith(edits[0]["path"]):
        explanation = "\n".join(explanation.splitlines()[:-1]).strip()
    return explanation, edits, deletes, runs, needs


def _loose_find(content: str, search: str):
    """Find `search` in `content` ignoring trailing spaces and line-ending differences; return exact text."""
    if search in content:
        return search
    c_lines = content.replace("\r\n", "\n").split("\n")
    s_lines = search.replace("\r\n", "\n").split("\n")
    strip = [l.rstrip() for l in s_lines]
    n = len(s_lines)
    for i in range(len(c_lines) - n + 1):
        if [l.rstrip() for l in c_lines[i:i + n]] == strip:
            exact = "\n".join(c_lines[i:i + n])
            if "\r\n" in content:
                exact = exact.replace("\n", "\r\n")
            if exact in content:
                return exact
    # Same lines but different indentation everywhere.
    stripped = [l.strip() for l in s_lines]
    for i in range(len(c_lines) - n + 1):
        if [l.strip() for l in c_lines[i:i + n]] == stripped and any(stripped):
            exact = "\n".join(c_lines[i:i + n])
            if "\r\n" in content:
                exact = exact.replace("\n", "\r\n")
            if exact in content:
                return exact
    return None


def check_edits(root: str, edits: list):
    """Resolve SEARCH text against disk. Returns (resolved_edits, problems)."""
    resolved, problems = [], []
    for e in edits:
        content = read_file(root, e["path"])
        if e["search"].strip() == "":
            body = e["replace"] if e["replace"].endswith("\n") or not e["replace"] else e["replace"] + "\n"
            resolved.append(dict(e, kind="write", replace=body, exists=content is not None))
            continue
        if content is None:
            problems.append(f"{e['path']}: file does not exist (use an empty SEARCH to create it).")
            continue
        exact = _loose_find(content, e["search"])
        if exact is None:
            problems.append(f"{e['path']}: the SEARCH text was not found. Current file:\n```\n{content}\n```")
            continue
        if content.count(exact) > 1:
            problems.append(f"{e['path']}: the SEARCH text appears {content.count(exact)} times; "
                            "include more surrounding lines so it is unique.")
            continue
        replace = e["replace"]
        if "\r\n" in content and "\r\n" not in replace:
            replace = replace.replace("\n", "\r\n")
        resolved.append(dict(e, kind="edit", search=exact, replace=replace, exists=True))
    return resolved, problems


# --------------------------------------------------------------------------
# Building opencode tool calls
# --------------------------------------------------------------------------

def _call(name: str, args: dict) -> dict:
    cid = f"{ID_PREFIX}_{uuid.uuid4().hex[:20]}"
    return {"id": cid, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def to_tool_calls(root: str, resolved: list, deletes: list, runs: list, tool_names: set):
    """Return (read_calls, action_calls)."""
    reads, actions, read_paths = [], [], set()
    for e in resolved:
        path = abs_path(root, e["path"])
        if e["exists"] and path not in read_paths and "read" in tool_names:
            reads.append(_call("read", {"filePath": path}))
            read_paths.add(path)
        if e["kind"] == "edit" and "edit" in tool_names:
            actions.append(_call("edit", {"filePath": path, "oldString": e["search"], "newString": e["replace"]}))
        elif e["kind"] == "edit":  # no edit tool: write the whole new file
            content = read_file(root, e["path"]) or ""
            actions.append(_call("write", {"filePath": path, "content": content.replace(e["search"], e["replace"], 1)}))
        else:
            actions.append(_call("write", {"filePath": path, "content": e["replace"]}))
    for rel in deletes:
        c = _call("bash", {"command": f'rm "{rel}"', "description": f"Delete {rel}"})
        actions.append(c)
    for cmd in runs:
        actions.append(_call("bash", {"command": cmd, "description": cmd[:60]}))
    return reads, actions


def remember(reads: list, actions: list, text: str):
    with _pending_lock:
        for c in actions:
            _our_edit_ids.add(c["id"])
        if reads:
            _pending[reads[0]["id"]] = {"calls": actions, "text": text}


def pending_for(messages: list):
    """If the last assistant turn was our read batch, return the stashed actions."""
    last = next((m for m in reversed(messages) if m.get("role") == "assistant"), None)
    if not last:
        return None
    with _pending_lock:
        for tc in last.get("tool_calls") or []:
            if tc.get("id") in _pending:
                return _pending.pop(tc["id"])
    return None


def finished_batch(messages: list):
    """If the last assistant turn was our action batch, return (results, all_ok, ran_command)."""
    last_i = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "assistant"), None)
    if last_i is None:
        return None
    tcs = messages[last_i].get("tool_calls") or []
    if not tcs or not all(tc.get("id") in _our_edit_ids for tc in tcs):
        return None
    results = [em._content_text(m.get("content")) for m in messages[last_i + 1:] if m.get("role") == "tool"]
    if not results:
        return None
    failed = any(re.search(r"\berror\b|not found|failed|must read|has been modified", r, re.I) for r in results)
    ran = any(tc.get("function", {}).get("name") == "bash" and not re.fullmatch(r'rm "(.+)"', _args(tc).get("command", ""))
              for tc in tcs)
    return results, not failed, ran

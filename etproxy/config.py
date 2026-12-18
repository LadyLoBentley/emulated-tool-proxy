"""Configuration: defaults < proxy.jsonc < environment variables < CLI flags."""

from __future__ import annotations

import argparse
import sys
import time
import json
import os
import re
from dataclasses import dataclass, field


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 4141
    upstream_url: str = ""          # e.g. https://example/api/v1 (the part before /chat/completions)
    upstream_api_key: str = ""      # empty = forward the client's Authorization header
    upstream_headers: dict = field(default_factory=dict)
    upstream_stream: bool = True    # stream from upstream when the client streams
    timeout: float = 600.0
    upstream_proxy: str = ""        # e.g. http://proxy.example.mil:8080; empty = env vars / system settings
    ca_file: str = ""               # extra CA bundle (PEM), e.g. DoD root CAs
    client_cert: str = ""           # client certificate (PEM) for mutual TLS
    client_key: str = ""            # its private key (PEM); empty if inside client_cert
    desc_chars: int = 300           # max chars of each tool description in the prompt
    param_desc_chars: int = 80      # max chars of each parameter description (0 = drop)
    tools_allow: list = field(default_factory=list)  # empty = expose all tools
    stop_after_call: bool = False
    rules: list = field(default_factory=list)  # coding rules added to every request
    tool_mode: str = "context"      # emulate | native | context (proxy reads files, model writes edit blocks)
    workspace: str = ""             # context mode: project root; empty = taken from opencode's prompt
    context_max_listed: int = 400   # context mode: files listed by name
    context_max_chars: int = 60000  # context mode: total characters of file contents per request
    context_max_file_chars: int = 30000
    context_include: list = field(default_factory=list)  # globs always shown, e.g. ["README.md"]
    context_auto: bool = True       # context mode: also send small files until maxChars is used
    context_auto_max_file_chars: int = 12000  # context mode: largest file sent automatically
    context_rounds: int = 8         # context mode: extra model calls per request for lookups / fixing blocks
    tool_placement: str = "both"    # system | user | both (system + short reminder in the last user message)
    tool_reminder: bool = True
    tool_primer: bool = True        # add a short made-up example exchange of the protocol
    retry_refusals: int = 1         # re-ask this many times when the model refuses instead of calling a tool
    log_prompt: bool = False        # print the outgoing messages to the console   # add "<tool_result" as a stop sequence
    log_level: str = "info"
    log_dir: str = ""               # if set, dump original/rewritten requests and raw replies here


def _strip_jsonc(text: str) -> str:
    # Remove // and /* */ comments outside strings, then trailing commas.
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1]); i += 2; continue
            if c == '"':
                in_str = False
            i += 1
        elif c == '"':
            in_str = True; out.append(c); i += 1
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(c); i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _env_expand(v):
    # Allow "{env:NAME}" like opencode does.
    if isinstance(v, str):
        return re.sub(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: os.environ.get(m.group(1), ""), v)
    return v


def _bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def load_file(cfg: Config, path: str) -> None:
    with open(path, encoding="utf-8-sig") as f:  # -sig: tolerate Notepad's BOM
        data = json.loads(_strip_jsonc(f.read()))
    listen, up, tools, log = (data.get(k) or {} for k in ("listen", "upstream", "tools", "log"))
    ctx = data.get("context") or {}
    for key, attr in (("workspace", "workspace"), ("maxFilesListed", "context_max_listed"),
                      ("maxChars", "context_max_chars"), ("maxFileChars", "context_max_file_chars"),
                      ("include", "context_include"), ("rounds", "context_rounds"),
                      ("autoInclude", "context_auto"), ("autoMaxFileChars", "context_auto_max_file_chars")):
        if ctx.get(key) is not None:
            setattr(cfg, attr, _env_expand(ctx[key]))
    rules = list(data.get("rules") or [])
    if data.get("rulesFile"):
        rpath = os.path.join(os.path.dirname(os.path.abspath(path)), _env_expand(data["rulesFile"]))
        with open(rpath, encoding="utf-8-sig") as rf:
            for line in rf:
                line = line.strip().lstrip("-*").strip()
                if line and not line.startswith("#"):
                    rules.append(line)
    if rules:
        cfg.rules = rules
    mapping = {
        "host": listen.get("host"), "port": listen.get("port"),
        "upstream_url": up.get("baseURL"), "upstream_api_key": up.get("apiKey"),
        "upstream_headers": up.get("headers"), "upstream_stream": up.get("stream"),
        "timeout": up.get("timeout"), "ca_file": up.get("caFile"), "upstream_proxy": up.get("proxy"),
        "client_cert": up.get("clientCert"), "client_key": up.get("clientKey"),
        "desc_chars": tools.get("maxDescriptionChars"), "param_desc_chars": tools.get("maxParamDescriptionChars"),
        "tools_allow": tools.get("allow"), "stop_after_call": tools.get("stopAfterCall"),
        "tool_placement": tools.get("placement"), "tool_mode": tools.get("mode"), "tool_primer": tools.get("primer"),
        "retry_refusals": tools.get("retryOnRefusal"), "log_prompt": log.get("prompt"),
        "log_level": log.get("level"), "log_dir": log.get("dir"),
    }
    for k, v in mapping.items():
        if v is not None:
            if isinstance(v, dict):
                v = {hk: _env_expand(hv) for hk, hv in v.items()}
            setattr(cfg, k, _env_expand(v))


ENV = {
    "ETP_HOST": ("host", str), "ETP_PORT": ("port", int),
    "ETP_UPSTREAM_URL": ("upstream_url", str), "ETP_UPSTREAM_API_KEY": ("upstream_api_key", str),
    "ETP_UPSTREAM_STREAM": ("upstream_stream", _bool), "ETP_TIMEOUT": ("timeout", float),
    "ETP_UPSTREAM_PROXY": ("upstream_proxy", str), "ETP_CA_FILE": ("ca_file", str), "ETP_CLIENT_CERT": ("client_cert", str), "ETP_CLIENT_KEY": ("client_key", str),
    "ETP_DESC_CHARS": ("desc_chars", int), "ETP_PARAM_DESC_CHARS": ("param_desc_chars", int),
    "ETP_TOOLS_ALLOW": ("tools_allow", lambda s: [x.strip() for x in s.split(",") if x.strip()]),
    "ETP_STOP_AFTER_CALL": ("stop_after_call", _bool),
    "ETP_WORKSPACE": ("workspace", str),
    "ETP_TOOL_PLACEMENT": ("tool_placement", str), "ETP_TOOL_MODE": ("tool_mode", str), "ETP_TOOL_PRIMER": ("tool_primer", _bool),
    "ETP_RETRY_ON_REFUSAL": ("retry_refusals", int), "ETP_LOG_PROMPT": ("log_prompt", _bool),
    "ETP_LOG_LEVEL": ("log_level", str), "ETP_LOG_DIR": ("log_dir", str),
}


def load(argv=None) -> Config:
    p = argparse.ArgumentParser(prog="etproxy", description="Emulated tool calling proxy for opencode")
    p.add_argument("--config", "-c", help="path to proxy.jsonc (default: ./proxy.jsonc if present)")
    p.add_argument("--host"); p.add_argument("--port", type=int)
    p.add_argument("--upstream-url"); p.add_argument("--upstream-api-key")
    p.add_argument("--header", action="append", default=[], help="extra upstream header 'Name: value' (repeatable)")
    p.add_argument("--no-upstream-stream", action="store_true")
    p.add_argument("--upstream-proxy"); p.add_argument("--ca-file"); p.add_argument("--client-cert"); p.add_argument("--client-key")
    p.add_argument("--desc-chars", type=int); p.add_argument("--param-desc-chars", type=int)
    p.add_argument("--stop-after-call", action="store_true")
    p.add_argument("--log-level"); p.add_argument("--log-dir")
    p.add_argument("--tool-placement", choices=["system", "user", "both"])
    p.add_argument("--tool-mode", choices=["emulate", "native", "context"])
    p.add_argument("--workspace", help="context mode: project folder (default: from opencode)")
    p.add_argument("--log-prompt", action="store_true", help="print each prompt sent to genAI.mil")
    p.add_argument("--check", action="store_true", help="print the settings in use and exit")
    a = p.parse_args(argv)

    cfg = Config()
    path = a.config
    if path is None:
        path = next((n for n in ("proxy.jsonc", "proxy.json") if os.path.exists(n)), None)
    elif not os.path.exists(path):
        # Accept proxy.json for proxy.jsonc and vice versa.
        root, ext = os.path.splitext(path)
        alt = root + (".json" if ext == ".jsonc" else ".jsonc" if ext == ".json" else ext)
        if os.path.exists(alt):
            print(f"etproxy: {path} not found, using {alt}", file=sys.stderr)
            path = alt
    url_from = "nowhere"
    if path:
        if not os.path.exists(path):
            p.error(f"config file not found: {os.path.abspath(path)}")
        load_file(cfg, path)
        url_from = (f"the config file {os.path.abspath(path)} "
                    f"(last saved {time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime(path)))})")
    else:
        url_from = f"nowhere (no proxy.jsonc in {os.getcwd()})"
    for stray in ("proxy.jsonc.txt", "proxy.json", "proxy.jsonc", "proxy.json.txt"):
        if os.path.exists(stray) and (not path or os.path.abspath(stray) != os.path.abspath(path)):
            print(f"etproxy: warning: found {os.path.abspath(stray)}. The proxy is reading {path or 'no file'} instead. "
                  "Keep just one settings file (delete or rename the other) so your edits are used.",
                  file=sys.stderr)
    if os.environ.get("ETP_UPSTREAM_URL"):
        url_from = "the ETP_UPSTREAM_URL environment variable"
    if a.upstream_url:
        url_from = "the --upstream-url flag"
    for name, (attr, conv) in ENV.items():
        if os.environ.get(name):
            setattr(cfg, attr, conv(os.environ[name]))
    for attr in ("host", "port", "upstream_url", "upstream_api_key", "desc_chars", "param_desc_chars", "log_level", "log_dir",
                 "ca_file", "client_cert", "client_key", "upstream_proxy"):
        v = getattr(a, attr)
        if v is not None:
            setattr(cfg, attr, v)
    for h in a.header:
        k, _, v = h.partition(":")
        cfg.upstream_headers[k.strip()] = v.strip()
    if a.no_upstream_stream:
        cfg.upstream_stream = False
    if a.tool_mode:
        cfg.tool_mode = a.tool_mode
    if a.workspace:
        cfg.workspace = a.workspace
    if a.tool_placement:
        cfg.tool_placement = a.tool_placement
    if a.log_prompt:
        cfg.log_prompt = True
    if a.stop_after_call:
        cfg.stop_after_call = True
    if not cfg.upstream_url:
        p.error(f"upstream URL is required (upstream.baseURL, ETP_UPSTREAM_URL or --upstream-url); looked in {url_from}")
    cfg.upstream_url = cfg.upstream_url.rstrip("/")
    cfg.upstream_url_source = url_from
    cfg.check_only = a.check
    return cfg

# etproxy: emulated tool calling proxy for opencode

A small local proxy between opencode and an OpenAI-compatible endpoint
(built for genAI.mil serving Gemini). When a request carries tools, it:

1. Removes `tools`, `tool_choice` and `parallel_tool_calls` from the request.
2. Describes the tools compactly in the system prompt (one line per parameter,
   descriptions trimmed), which is usually 3-4x smaller than the JSON schemas.
3. Rewrites earlier tool calls and tool results in the history as plain text.
4. Reads the model's reply, finds `<tool_call>{"name": ..., "arguments": {...}}</tool_call>`
   blocks, and returns them to opencode as standard `tool_calls`, streaming or not.

Requests without tools pass through unchanged.

Python 3.9+ and the standard library only. Nothing to install.

## Run

    cp proxy.example.jsonc proxy.jsonc      # set upstream.baseURL
    python -m etproxy                        # or: python -m etproxy -c proxy.jsonc

Then point opencode at it; see `opencode.example.jsonc`. Every setting can also be
given as an environment variable (`ETP_UPSTREAM_URL`, `ETP_UPSTREAM_API_KEY`,
`ETP_PORT`, `ETP_DESC_CHARS`, `ETP_PARAM_DESC_CHARS`, `ETP_TOOLS_ALLOW`,
`ETP_STOP_AFTER_CALL`, `ETP_UPSTREAM_STREAM`, `ETP_TIMEOUT`, `ETP_LOG_LEVEL`,
`ETP_LOG_DIR`) or a CLI flag (`python -m etproxy --help`).

Order: defaults, then proxy.jsonc, then environment, then CLI flags.

## Tuning for token limits

- `tools.maxDescriptionChars` / `maxParamDescriptionChars`: lower to save more.
- `tools.allow`: expose only the tools you use.
- The log line `emulating N tools (native schema X chars -> prompt ~Y chars)` shows the saving.

## Debugging

Set `log.dir` (or `--log-dir logs`) to save every client request, rewritten
upstream request and raw model reply. If the model writes a malformed block, the
proxy tries to repair it; if it can't, it shows the raw text in opencode instead of
dropping it.

## Tests

    python -m unittest tests.test_proxy -v   # run from the repo folder

# Emulated Tool Proxy

This small program sits between **opencode** and **genAI.mil**. It helps opencode use tools like reading files, editing and running commands, and it uses fewer tokens to do it.

You start the proxy in one terminal window, then point opencode at it. That's it.

```
opencode  ──►  proxy (on your computer)  ──►  genAI.mil (Gemini)
```

> **Heads up:** this hasn't been tested against genAI.mil yet. If something fails, see [If something goes wrong](#if-something-goes-wrong).

---

## What you need

- A computer on the **RDTE network** (genAI.mil only works from there).
- **uv**, the Python tool manager. It installs the right Python for you, so you don't need Python already. (Plain Python 3.9+ also works; see [Without uv](#without-uv).)
- **opencode** installed.
- Your genAI.mil **API URL** and an **API key** (see [About the CAC](#about-the-cac)).

Check that uv is installed:

```
uv --version
```

If it isn't, install it from [docs.astral.sh/uv](https://docs.astral.sh/uv/getting-started/installation/) or ask your IT team.

---

## Step 1: Get the code

**Option A: with git**

```bash
git clone https://github.com/LadyLoBentley/emulated-tool-proxy.git
cd emulated-tool-proxy
```

**Option B: without git**

1. On the GitHub page, click the green **Code** button, then **Download ZIP**.
2. Unzip it.
3. Open a terminal in the unzipped folder (`emulated-tool-proxy-main`).

If GitHub is blocked on the RDTE computer, download the ZIP somewhere else and move it over the way your site allows.

---

## Step 2: Make your settings file

Copy the example settings file:

| Mac / Linux | Windows (PowerShell) |
|---|---|
| `cp proxy.example.jsonc proxy.jsonc` | `Copy-Item proxy.example.jsonc proxy.jsonc` |

Open `proxy.jsonc` in any text editor. You only **have to** change one line:

```jsonc
"baseURL": "https://YOUR-GENAI-MIL-ENDPOINT/v1",
```

Put your genAI.mil API address here. Use the part **before** `/chat/completions`. For example, if the full address is `https://example.mil/api/v1/chat/completions`, enter `https://example.mil/api/v1`.

Leave everything else as it is for now.

**Keep just one settings file.** The proxy reads `proxy.jsonc` (or `proxy.json` if there's no `proxy.jsonc`). If you have both, or Notepad saved yours as `proxy.jsonc.txt` (Windows hides the `.txt`), your edits may land in a file the proxy isn't reading. Run `dir proxy*` and make sure only one of them is there besides `proxy.example.jsonc`. The proxy also warns you if it finds more than one.

---

## Step 3: Give the proxy your API key

Do this in the same terminal window you'll start the proxy from. The key isn't saved anywhere, so you'll set it again each time you open a new window.

**Mac / Linux**
```bash
export GENAI_MIL_API_KEY="paste-your-key-here"
```

**Windows (PowerShell)**
```powershell
$env:GENAI_MIL_API_KEY = "paste-your-key-here"
```

---

## Step 4: Start the proxy

Still in the same folder and the same window:

```
uv run python -m etproxy -c proxy.jsonc
```

The first time, uv may take a moment to set up Python. After that it starts right away.
You **don't** need to run `uv init` or `uv sync` first. The repo already has the files uv needs.

You should see something like:

```
INFO emulated tool proxy on http://127.0.0.1:4141/v1 -> https://...
```

**Leave this window open.** The proxy only runs while it's open. To stop it, press `Ctrl + C`.

Want to check that it can reach genAI.mil? Open a **second** terminal and run:

```bash
curl http://127.0.0.1:4141/v1/models
```

If you get back a list of models, you're connected. If you get an error, see [If something goes wrong](#if-something-goes-wrong).

---

## Step 5: Point opencode at the proxy

Create a file called `opencode.jsonc`. Put it either:
- in the project folder you'll use opencode in (affects that project only), or
- at `~/.config/opencode/opencode.jsonc` (affects every project). On Windows that's `C:\Users\<you>\.config\opencode\opencode.jsonc`.

Paste this in:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "etp": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "genAI.mil (emulated tools)",
      "options": {
        "baseURL": "http://127.0.0.1:4141/v1",
        "apiKey": "local"   // the real key is in the proxy, this is just a placeholder
      },
      "models": {
        "gemini-2.5-pro": {   // change to the model name genAI.mil uses
          "name": "Gemini 2.5 Pro (emulated tools)",
          "tool_call": true,  // keep this true, or opencode stops sending tools
          "limit": { "context": 128000, "output": 8192 }
        }
      }
    }
  },
  "model": "etp/gemini-2.5-pro"
}
```

The model name (`gemini-2.5-pro`) is a guess. Use one from the list that `curl http://127.0.0.1:4141/v1/models` showed you, and change it in **both** places.

---

## Step 6: Try it

Open a **new** terminal (keep the proxy window running), go to a project folder, and start opencode:

```bash
opencode
```

Ask: *"List the files in this folder."*

If it works, opencode shows a tool being used (like `list` or `bash`) and then answers. If it just writes a made-up list, the tools aren't working. See below.

---

## Every time after that

You only do Steps 1, 2 and 5 once. After that, each session is:

1. Open a terminal in the `emulated-tool-proxy` folder.
2. Set your key (Step 3).
3. Run `uv run python -m etproxy -c proxy.jsonc` and leave it open.
4. Use opencode in another window.

---

## About the CAC

genAI.mil sign-in uses your CAC. The proxy can send an **API key or token**, but it **can't read your CAC card directly** yet.

- **If genAI.mil lets you create an API key or token** after you sign in with your CAC, use that key in Step 3. You're all set.
- **If every request needs the CAC card itself,** the proxy can't do that yet. Let us know and we'll add it.

Also, if you see an error about a **certificate** (`CERTIFICATE_VERIFY_FAILED`), your computer doesn't trust the DoD certificates yet. Get the DoD root CA bundle as a `.pem` file from your IT team, then put its path in `proxy.jsonc`:

```jsonc
"caFile": "/path/to/dod-roots.pem",
```

---

## If something goes wrong

| What you see | What to try |
|---|---|
| `Python was not found; run without arguments to install from the Microsoft Store` | That's Windows' placeholder, not real Python. Use the `uv run ...` command from Step 4 and uv supplies Python for you. |
| `uv` is not recognized | uv isn't installed, or you need to open a new terminal after installing it. |
| You ran `uv init` and now have extra files (`main.py`, a different `pyproject.toml`) | Not needed. Delete `main.py` and `.python-version`, and get a fresh copy of `pyproject.toml` from the repo (or just re-download the code). |
| `upstream URL is required` | You're not in the `emulated-tool-proxy` folder, or `baseURL` in `proxy.jsonc` is empty. |
| `No module named etproxy` | You're not in the `emulated-tool-proxy` folder. `cd` into it (the one with the `etproxy` folder inside). |
| `Address already in use` | The proxy is already running in another window, or change `"port"` in `proxy.jsonc` **and** `baseURL` in `opencode.jsonc`. |
| `CERTIFICATE_VERIFY_FAILED` | See the certificate note in [About the CAC](#about-the-cac). |
| `401` or `403` | The API key is wrong, missing or expired. Redo Step 3 in the proxy's window. |
| `404` / "can't find endpoint" | The proxy window shows a `genAI.mil returned HTTP 404 for POST <address>` line with hints. If it says `stream=true`, the proxy switches to non-streaming automatically and tries again. If it mentions `native tools`, genAI.mil probably doesn't accept tool definitions directly, so switch back to `"mode": "emulate"`. Otherwise the `baseURL` or model name is probably wrong. |
| `can't find the host` or `urlopen error [Errno 11001] getaddrinfo failed` | The computer can't look up genAI.mil's address. Check, in this order: (1) `baseURL` in `proxy.jsonc` is the real genAI.mil address, typed exactly; (2) this computer is on the RDTE network or VPN; (3) whether your network needs a web proxy. If it does, put it in `"proxy"` under `upstream` in `proxy.jsonc` (ask IT for the address). |
| Not sure which address or file the proxy is using | Run `uv run python -m etproxy -c proxy.jsonc --check`. It prints the genAI.mil address, the file it was read from, and the other settings, then exits. |
| `upstream unreachable` (other) | The computer can't reach genAI.mil. Check that you're on the RDTE network. |
| A long error ending in `self.rfile.readline(65537)` and `ConnectionResetError` / `WinError 10054` | Harmless. It just means opencode closed a connection. Newer versions of the proxy no longer print it; get the latest code. |
| `got an HTTPS (TLS) connection on the plain-HTTP port` | In `opencode.jsonc`, `baseURL` must be `http://127.0.0.1:4141/v1`, with `http`, not `https`. |
| The model says it "doesn't have access" to files or the repo, or makes up answers instead of using tools | See [When the model won't use tools](#when-the-model-wont-use-tools). |
| Something else weird | Add `"dir": "logs"` under `"log"` in `proxy.jsonc` and restart. Each request and reply is then saved in a `logs` folder, which makes it much easier to see what went wrong. |

---

## When the model won't use tools

The proxy window says `emulating N tools`, but the model answers that "code and git are not attached" or that it has no access. That's genAI.mil's own instructions telling Gemini it can't see files. The proxy works around this in three ways, all on by default:

- It explains to the model that it doesn't need anything attached. It only writes a request, and opencode runs it on your computer.
- It shows the model a short made-up example of a tool call (`"primer": true`).
- If the model still says it has no access, the proxy quietly asks again once (`"retryOnRefusal": 1`). When this happens the proxy window shows `asking again`. Because of this, replies appear all at once instead of word by word.

If it still refuses:

1. **Start a new opencode session.** Once a chat has "I can't access files" in it, the model tends to repeat it.
2. **Watch what's sent.** Start the proxy with `--log-prompt`, ask again, and look at the lines between `---- model reply ----` and `---- end of reply ----`. If you see `<tool_call>`, it worked.
3. **Try `"placement": "user"`** under `"tools"` in `proxy.jsonc`, then restart the proxy.
4. **Use a Pro model** if you're on Flash or Lite.
5. **Try context mode** (see below). This is the approach that works with other genAI.mil proxies.
6. **Try native mode.** If genAI.mil supports tool calling directly (another proxy that works with it suggests it might), set `"mode": "native"` under `"tools"`. opencode's real tool definitions are then sent with trimmed descriptions, so it still saves tokens. The proxy window shows `native tools: ... chars`.

---

## Context mode (recommended if the model says code "is not attached")

In context mode the model never hears about tools at all, so genAI.mil's instructions never get in the way:

1. The proxy reads your project itself. It sends the model a list of your files, plus the full text of every file you mention (by name or path) and any files the model asks for.
2. The model answers in plain text, with "change this to that" blocks:
   ```
   src/app.py
   <<<<<<< SEARCH
       return a - b
   =======
       return a + b
   >>>>>>> REPLACE
   ```
   It can also write `DELETE: path` to delete a file, `RUN: command` to run a command, or `NEED: path` to see another file.
3. The proxy turns that into opencode's normal edit, write and command steps. opencode applies them and asks for your approval as usual. You'll briefly see opencode read each file before it edits it. That's expected, because opencode needs that before making changes.

Context mode is the **default**. When the proxy starts, check that the first lines say `=== TOOL MODE: CONTEXT ...`. If they don't, your `proxy.jsonc` probably has `"mode": "emulate"` under `"tools"`. Change it to `"context"`, or start with `--tool-mode context`.

**What it can do, compared with regular tools.** Behind the scenes the model can:
- read any file (`NEED: path`), or part of a long file (`NEED: path:200-320`),
- search the whole project (`GREP: pattern`) and list folders (`LIST: folder`),
- create, edit and delete files, across as many files as needed,
- run commands such as tests or git (`RUN: ...`) and see the output, then keep going.

It can do several lookups in a row (up to `"rounds"`, default 8) before answering, so it works on real projects, not just small ones. Edits and commands still go through opencode, so you approve them the same way as always.

**Differences from regular tools:**
- Each lookup round is an extra request to genAI.mil, so a big task can take a bit longer.
- Everything sent has to fit within `"maxChars"` per request (default 60,000 characters, about 15,000 tokens). Raise it in `proxy.jsonc` if your model allows more. Gemini Pro handles far more.
- opencode extras like the to-do list, web fetch and sub-agents aren't used in this mode.

Tips:
- **Which files get sent:** files you mention (by path, by name, or by name without the extension, like "app"), files the model asks for or talks about, and then other small files until the `maxChars` budget is used. On small projects that means the whole project.
- The proxy window shows each file it sent and why (`context mode: round 1, project ..., 3 file(s) sent: src/app.py (mentioned), README.md (auto), ...`).
- If the window says it can't find the project folder, set `"workspace"` under `"context"` in `proxy.jsonc` to your project folder.
- Big projects: mentioned files come first, and everything is capped at `maxChars` characters per request. Raise it if your model allows more. Set `"autoInclude": false` under `"context"` to send only mentioned files.

---

## Coding rules

`proxy.jsonc` has a `"rules"` list that goes to the model with every request, alongside the tool instructions. The example starts with rules like "keep the existing formatting" and "change only what the task requires, but fix it properly". Add, remove or reword them to suit you:

```jsonc
"rules": [
  "Keep the existing formatting, indentation and quote style. Do not reformat untouched lines.",
  "Change only what the task requires, but fix it properly; don't reformat, rename or restructure code you weren't asked to touch."
],
```

If you'd rather keep them in a separate file, put one rule per line in `rules.txt` (next to `proxy.jsonc`) and set `"rulesFile": "rules.txt"`. Restart the proxy after changing rules. The proxy window shows how many rules are active (`N coding rules`).

This works even if genAI.mil ignores opencode's own `AGENTS.md`, because the proxy adds the rules itself.

---

## Without uv

If you'd rather use Python directly (3.9 or newer), Step 4 becomes:

| Mac / Linux | Windows |
|---|---|
| `python3 -m etproxy -c proxy.jsonc` | `py -m etproxy -c proxy.jsonc` |

On Windows, if you see "Python was not found", real Python isn't installed. Install it from [python.org](https://www.python.org/downloads/) (tick "Add python.exe to PATH"), or use uv instead.

---

## Saving more tokens

In `proxy.jsonc`:

- `"allow": ["read", "edit", "write", "bash", "grep", "glob", "list"]` sends the model only the tools you actually use. This saves the most.
- Lower `"maxDescriptionChars"` (for example, to `150`) to shorten tool descriptions. If the model starts using tools wrong, raise it again.

When a request comes in, the proxy window shows how much it shrank the tool definitions.

---

More detail on how it works and every setting: [docs/how-it-works.md](docs/how-it-works.md).

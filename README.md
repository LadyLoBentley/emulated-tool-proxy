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
- **Python 3.9 or newer.** Nothing else to install.
- **opencode** installed.
- Your genAI.mil **API URL** and an **API key** (see [About the CAC](#about-the-cac)).

Check that Python is installed:

| Mac / Linux | Windows (PowerShell) |
|---|---|
| `python3 --version` | `py --version` |

If you get "command not found", install Python from [python.org](https://www.python.org/downloads/) or ask your IT team.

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

| Mac / Linux | Windows (PowerShell) |
|---|---|
| `python3 -m etproxy` | `py -m etproxy` |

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
3. Start the proxy (Step 4) and leave it open.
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
| `upstream URL is required` | You're not in the `emulated-tool-proxy` folder, or `baseURL` in `proxy.jsonc` is empty. |
| `No module named etproxy` | You're not in the `emulated-tool-proxy` folder. `cd` into it. |
| `Address already in use` | The proxy is already running in another window, or change `"port"` in `proxy.jsonc` **and** `baseURL` in `opencode.jsonc`. |
| `CERTIFICATE_VERIFY_FAILED` | See the certificate note in [About the CAC](#about-the-cac). |
| `401` or `403` | The API key is wrong, missing or expired. Redo Step 3 in the proxy's window. |
| `404` | The `baseURL` is probably wrong. Check the part before `/chat/completions`. |
| `upstream unreachable` | The computer can't reach genAI.mil. Check that you're on the RDTE network. |
| opencode makes up answers instead of using tools | Make sure `"tool_call": true` is set. Then try a bigger model (Pro rather than Flash). |
| Something else weird | Add `"dir": "logs"` under `"log"` in `proxy.jsonc` and restart. Each request and reply is then saved in a `logs` folder, which makes it much easier to see what went wrong. |

---

## Saving more tokens

In `proxy.jsonc`:

- `"allow": ["read", "edit", "write", "bash", "grep", "glob", "list"]` sends the model only the tools you actually use. This saves the most.
- Lower `"maxDescriptionChars"` (for example, to `150`) to shorten tool descriptions. If the model starts using tools wrong, raise it again.

When a request comes in, the proxy window shows how much it shrank the tool definitions.

---

More detail on how it works and every setting: [docs/how-it-works.md](docs/how-it-works.md).

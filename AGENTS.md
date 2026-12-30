# AGENTS.md

## Locations
- `E:\Users\jio\Documents\plamo3-translate-local` is the single base for code **and** runtime (GitHub `Rokurolize/plamo3-translate-local`). The GGUF model folders, `.plamo_access_token`, and logs live there too; all are gitignored. Open it as the project.
- The old `E:\Users\jio\Documents\デフォルトプロジェクト` folder is legacy (its Japanese path bytes broke cmd.exe under some codepages). Do not run or edit from it.
- Python edits need a manager restart to take effect.

## Architecture
- `manager.py` is stdlib-only: WebUI/control API on `127.0.0.1:8000`, proxies `/v1/*` to `llama-server` on `8001`, optional token-gated listener on `0.0.0.0:8445` forwarded by Tailscale Funnel port `10000`, path `/plamo/`.
- `console.py` owns everything printed in the console window (Japanese, one line per burst of requests). `llama-server` stdout is piped to `llama-server-<port>.log`; the pipe must always be drained or the server freezes. Never print or log source/translated text on success.
- Cached translations must never cross models: keys use `Manager.session`'s tag, and a result is stored only while that same session is still current. Do not key on `Manager.model`.
- Fixed contracts: alias `plamo-3-translate` (clients depend on it); `CTX = 32768` is the model training limit, not a tunable.
- `llama-server` must be build >= b12182; `unknown tokenizer: 'plamo3'` means upgrade llama.cpp, not a prompt bug.
- Raw PFML pass-through must begin exactly `<|plamo:tag|>dataset<|plamo:msg|>translation`; source text and ordinary chat messages must not contain literal `<|plamo:` tokens (Jinja parser error).

## Hard rules
- Keep `.bat` files pure ASCII and use `%~dp0`. A non-ASCII byte in a comment once made cmd.exe (under a different console codepage) execute `'oint'` / `'0.8b'`.
- Never commit `.plamo_access_token`, `*.gguf`, `*.log`, `**/.cache/`. Rotate a leaked token by deleting the file and restarting.
- `start-plamo.bat` is idempotent: it probes `/api/status`, then restarts the loaded model if the manager is up. `/api/restart` must stop before `start_model()` (which short-circuits when the same model is already loaded). User shortcuts point here.
- In `Handler`, keep `close_connection = True` on `ConnectionError` (dead clients used to spin a core) and stream SSE with `read1()`/`flush()` (buffered `read()` breaks streaming).

## WebUI (`webui/index.html`, one self-contained file)
- Desktop shows both panels (JA→EN, EN→JA) at once; phones (≤900px) use `.dir-tab` tabs for one direction at a time. The 📋 button left of "Original" pastes/replaces and translates; ✕ next to it clears both boxes (an empty clipboard must NOT clear text). ⧉ copy sits left of "Translation".
- Mobile CSS keeps text inputs at 16px and touch targets ≥36px (iOS auto-zoom / usability). The Fit control was removed deliberately.
- The highlight mirror must reproduce `textarea.value` exactly: `paraRanges()` keeps real separators (`\n` or `\n[ \t]*\n`), never hard-code `'\n\n'`. Each paragraph is a `data-para` node used for real line-box scroll sync. Both mirrors need definite height (`height:100%`) or the highlight offset equals `scrollTop`.
- `#reader` covers only `.boards`; keep the topbar visible and clickable. Clicking anything but the text closes it, while text clicks, selection drags and the scrollbar must not. Do not bring back a full-window dialog that needs a trip to a Back button (desktop).
- `.resize-handle` resizes the source box (pointer/touch + arrow keys) and persists the height in localStorage.

## Verify
```sh
uv run --no-project python -m py_compile manager.py console.py fetch-models.py translate_test.py
curl.exe http://127.0.0.1:8000/api/status
uv run --no-project python translate_test.py
curl.exe -o NUL -w "%{http_code}" http://127.0.0.1:8445/          # expect 404
curl.exe -o NUL -w "%{http_code}" "http://127.0.0.1:8445/?token=<token>"  # expect 302
```
- On this machine `python` is not on PATH; `uv` is. There is no test runner — `translate_test.py` is the smoke test. Check UI at desktop width and 375 px.

## Windows autostart
- Autostart is a shortcut `PLaMo 3 Translate.lnk` in the user's Startup folder (`shell:startup`) running `start-plamo.bat`. **Do not register a Scheduled Task** — one was deliberately removed (its output-discarding wrapper showed an unlabelled black console). `start-plamo.bat` sets `title PLaMo 3 Translate` so the window is identifiable.
- Stopping the service means killing the `uv → python → llama-server` tree; the console window only hosts it. `setup-windows.ps1 -RegisterStartup` recreates the Startup shortcut.

## Reference
README.md; docs/SETUP.md, API.md, ARCHITECTURE.md, TAILSCALE.md, NOTES.md (bug history).

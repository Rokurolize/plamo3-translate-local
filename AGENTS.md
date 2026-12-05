# AGENTS.md

## Locations
- `E:\Users\jio\Documents\デフォルトプロジェクト` is the live runtime copy (no git); `E:\Users\jio\Documents\plamo3-translate-local` is the git repo (GitHub `Rokurolize/plamo3-translate-local`). Sync code changes between them; Python edits need a manager restart to take effect. Model GGUFs, `.plamo_access_token`, and logs exist only in the runtime folder.
- **Open `plamo3-translate-local` as the project** for code work, commits, and handoff to another agent — it is the git repo and its path is ASCII-only. Open the runtime folder only to operate/debug the live service. The repo has no GGUFs; run `fetch-models.py --all --verify` there before testing translation.

## Architecture
- `manager.py` is stdlib-only: WebUI/control API on `127.0.0.1:8000`, proxies `/v1/*` to `llama-server` on `8001`, optional token-gated listener on `0.0.0.0:8445` forwarded by Tailscale Funnel port `10000`, path `/plamo/`.
- Fixed contracts: alias `plamo-3-translate` (clients depend on it); `CTX = 32768` is the model training limit, not a tunable.
- `llama-server` must be build >= b12182; `unknown tokenizer: 'plamo3'` means upgrade llama.cpp, not a prompt bug.
- Raw PFML pass-through must begin exactly `<|plamo:tag|>dataset<|plamo:msg|>translation`; source text and ordinary chat messages must not contain literal `<|plamo:` tokens (Jinja parser error).

## Hard rules
- Keep `.bat` files pure ASCII and use `%~dp0`. A non-ASCII byte once made cmd.exe under Task Scheduler execute `'oint'` / `'0.8b'`.
- Never commit `.plamo_access_token`, `*.gguf`, `*.log`, `**/.cache/`. Rotate a leaked token by deleting the file and restarting.
- `start-plamo.bat` is idempotent: it probes `/api/status`, then restarts the loaded model if the manager is up. `/api/restart` must stop before `start_model()` (which short-circuits when the same model is already loaded). User shortcuts point here.
- `run-at-logon.bat` discards output; do not add unbounded logging.
- In `Handler`, keep `close_connection = True` on `ConnectionError` (dead clients used to spin a core) and stream SSE with `read1()`/`flush()` (buffered `read()` breaks streaming).

## WebUI (`webui/index.html`, one self-contained file)
- Two simultaneous panels (JA→EN, EN→JA). Single 📋 button left of "Original" pastes/replaces and translates, or clears both boxes if the clipboard is empty; ⧉ copy sits left of "Translation". Do not reintroduce a separate Clear button.
- The highlight mirror must reproduce `textarea.value` exactly: `paraRanges()` keeps real separators (`\n` or `\n[ \t]*\n`), never hard-code `'\n\n'`. Each paragraph is a `data-para` node used for real line-box scroll sync. Both mirrors need definite height (`height:100%`) or the highlight offset equals `scrollTop`.
- `.resize-handle` resizes the source box (pointer/touch + arrow keys) and persists the height in localStorage.

## Verify
```sh
uv run --no-project python -m py_compile manager.py fetch-models.py translate_test.py
curl.exe http://127.0.0.1:8000/api/status
uv run --no-project python translate_test.py
curl.exe -o NUL -w "%{http_code}" http://127.0.0.1:8445/          # expect 404
curl.exe -o NUL -w "%{http_code}" "http://127.0.0.1:8445/?token=<token>"  # expect 302
```
- On this machine `python` is not on PATH; `uv` is. There is no test runner — `translate_test.py` is the smoke test. Check UI at desktop width and 375 px.

## Windows service
- Task `PLaMo 3 Translate`, AtLogOn for the current user, action `run-at-logon.bat` → `start-plamo.bat`. `Stop-ScheduledTask` does NOT kill the detached `uv → python → llama-server` tree; stop those PIDs manually. The Startup shortcut was removed intentionally.

## Reference
README.md; docs/SETUP.md, API.md, ARCHITECTURE.md, TAILSCALE.md, NOTES.md (bug history).

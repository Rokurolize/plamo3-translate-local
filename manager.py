#!/usr/bin/env python3
"""
PLaMo 3 Translate - local model manager.

Serves the translation WebUI (./webui), reverse-proxies /v1/* to a
user-supplied llama-server child process, and exposes a control API:

  GET  /api/status    -> {"running": bool, "loading": bool, "model": "8b"|"2b"|"0.8b"|null, ...}
  POST /api/switch    {"model": "8b"|"2b"|"0.8b"}  -> stops the current server, loads the new model, waits for health
  POST /api/stop      -> stops the model server
  POST /api/restart   -> restarts the currently loaded model (default: 0.8b)

Everything else: static files from ./webui, PWA manifest/icon, /v1/* (and /health,
/props, /slots*) is proxied to llama-server. Requires only the Python standard library.

Launch (Windows):
  start-plamo.bat [0.8b|2b|8b] [port]      (ports: manager 8000, llama-server 8001 internally)
  python manager.py --model 8b --port 8000 --backend-port 8001

Optional dual-engine mode (keeps a fast 2B instance hot alongside 8B):
  python manager.py --model 8b --parallel 2 --fast-model 2b --fast-port 8002
  (Requests with "model": "plamo-3-translate-fast" route to the 2B backend.)

llama-server discovery (first match wins):
  --llama-server PATH, $env:PLAMO_LLAMA_SERVER, ./llama-cuda/llama-server.exe,
  PATH lookup, a winget install under $env:LOCALAPPDATA\\Microsoft\\WinGet\\Packages\\ggml.llamacpp_*
"""
import argparse
import atexit
import codecs
import hashlib
import http.client
import json
import os
import queue
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import console

HERE = Path(__file__).resolve().parent
LLAMA_SERVER = None        # resolved in main(); see find_llama_server()
LLAMA_BACKEND = "unknown"  # "cuda" | "vulkan" | "cpu" | "unknown"
ALIAS = "plamo-3-translate"
FAST_ALIAS = "plamo-3-translate-fast"
CTX = 32768                # model's training limit (32,768 tokens)
DEFAULT_STOP = ["<|plamo:tag|>", "<|plamo:bos|>"]
TOKEN_FILE = HERE / ".plamo_access_token"
CACHE_DB_FILE = HERE / ".plamo_cache.sqlite"
GATE_TOKEN = ""            # set in main(); URL token = session cookie derivation key
GATE_HOST = "0.0.0.0"      # public listener (Tailscale Funnel forwards here)
GATE_PORT = 0              # 0 = public listener disabled
GATE_PATH = "/plamo"       # external path prefix configured in Tailscale Funnel

# Empirically tuned defaults for RTX 4070 12 GB + CUDA 13.5 (976.8 tok/s agg @ 64-way, 7.4 GiB VRAM)
LLAMA_PARALLEL = 64
LLAMA_NGL = 99
LLAMA_FLASH_ATTN = "on"
LLAMA_KV_TYPE = "q8_0"
LLAMA_BATCH_SIZE = 2048
LLAMA_UBATCH_SIZE = 1024
LLAMA_SPLIT_MODE = "none"
CACHE_MAX_ENTRIES = 50000

_ICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
    b'<rect width="128" height="128" rx="28" fill="#2f6fdd"/>'
    b'<text x="64" y="82" text-anchor="middle" font-family="system-ui,sans-serif" '
    b'font-size="56" font-weight="700" fill="#ffffff">P3</text>'
    b'</svg>'
)


def build_manifest(base_path: str = "") -> bytes:
    prefix = base_path.rstrip("/")
    start_url = (prefix + "/") if prefix else "/"
    manifest = {
        "name": "PLaMo 3 Translate",
        "short_name": "PLaMo 3",
        "start_url": start_url,
        "scope": start_url,
        "display": "standalone",
        "background_color": "#14171c",
        "theme_color": "#2f6fdd",
        "icons": [
            {
                "src": f"{prefix}/icon.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            }
        ],
        "share_target": {
            "action": start_url,
            "method": "GET",
            "params": {"title": "title", "text": "text", "url": "url"},
        },
    }
    return json.dumps(manifest, ensure_ascii=False).encode("utf-8")


def load_or_create_token(explicit=None):
    """Persistence: reuse the token across restarts; rotate by deleting TOKEN_FILE."""
    for value in (explicit, os.environ.get("PLAMO_GATE_TOKEN")):
        if value and value.strip():
            return value.strip()
    if TOKEN_FILE.exists():
        value = TOKEN_FILE.read_text(encoding="ascii").strip()
        if value:
            return value
    value = secrets.token_urlsafe(24)
    TOKEN_FILE.write_text(value, encoding="ascii")
    try:
        TOKEN_FILE.chmod(0o600)
    except OSError:
        pass
    return value


_MODELS = {
    "8b":   ("plamo-3-translate-8b-GGUF",   "plamo-3-translate-8b-Q4_K_M.gguf"),
    "2b":   ("plamo-3-translate-2b-GGUF",   "plamo-3-translate-2b-Q4_K_M.gguf"),
    "0.8b": ("plamo-3-translate-0.8b-GGUF", "plamo-3-translate-0.8b-Q4_K_M.gguf"),
}
_ALIASES = {
    "8b": "8b", "8B": "8b",
    "2b": "2b", "2B": "2b",
    "0.8b": "0.8b", "0.8B": "0.8b", "08b": "0.8b", "08B": "0.8b",
}


def norm_model(name):
    return _ALIASES.get(str(name).strip()) if name is not None else None


def detect_llama_backend(server_path) -> str:
    if not server_path:
        return "unknown"
    parent = Path(server_path).resolve().parent
    if (parent / "ggml-cuda.dll").is_file() or (parent / "libggml-cuda.so").is_file():
        return "cuda"
    if (parent / "ggml-vulkan.dll").is_file() or (parent / "libggml-vulkan.so").is_file():
        return "vulkan"
    return "cpu"


def find_llama_server(explicit=None):
    """Locate llama-server(.exe), preferring explicit/CUDA builds over WinGet Vulkan."""
    for value in (explicit, os.environ.get("PLAMO_LLAMA_SERVER")):
        if value and Path(value).is_file():
            return Path(value)
    for local_candidate in (
        HERE / "llama-cuda" / "llama-server.exe",
        HERE / "llama-cuda" / "llama-server",
        HERE / "llama-server.exe",
    ):
        if local_candidate.is_file():
            return local_candidate
    found = shutil.which("llama-server")
    if found:
        return Path(found)
    packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    for candidate in sorted(packages.glob("ggml.llamacpp_*/llama-server.exe")):
        if candidate.is_file():
            return candidate
    return None


class TranslationCache:
    """Thread-safe persistent SQLite (WAL) + hot in-memory LRU cache with in-flight coalescing."""

    def __init__(self, db_path: Path | None = None, max_entries: int = 50000, ram_entries: int = 1024):
        self.max_entries = max(0, max_entries)
        self.ram_entries = max(0, min(ram_entries, max_entries))
        self._lock = threading.Lock()
        self._ram: OrderedDict[str, tuple[int, str, bytes]] = OrderedDict()
        self._inflight: dict[str, tuple[threading.Event, list]] = {}
        self._db: sqlite3.Connection | None = None
        self._writes = 0
        if db_path is not None and self.max_entries > 0:
            try:
                conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=5.0)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS cache ("
                    "k TEXT PRIMARY KEY, status INTEGER NOT NULL, "
                    "ctype TEXT NOT NULL, body BLOB NOT NULL, ts REAL NOT NULL)"
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_ts ON cache(ts)")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS model_files (model TEXT PRIMARY KEY, ident TEXT NOT NULL)"
                )
                conn.commit()
                self._db = conn
            except Exception as e:
                print(f"[manager] warning: SQLite cache disabled ({e})", file=sys.stderr)
                self._db = None

    def model_tag(self, name: str, path: Path) -> str:
        """Cache identity of a weights file.

        The first file seen for a model keeps the plain name, so entries saved before
        files were tracked stay valid; a replaced file gets its own tag.
        """
        st = path.stat()
        ident = f"{st.st_size}-{st.st_mtime_ns}"
        with self._lock:
            if self._db is not None:
                try:
                    self._db.execute("INSERT OR IGNORE INTO model_files(model, ident) VALUES(?, ?)", (name, ident))
                    self._db.commit()
                    row = self._db.execute("SELECT ident FROM model_files WHERE model = ?", (name,)).fetchone()
                    if row and row[0] == ident:
                        return name
                except sqlite3.Error:
                    pass
        return f"{name}@{ident}"

    def size(self) -> int:
        with self._lock:
            if self._db is not None:
                try:
                    row = self._db.execute("SELECT COUNT(*) FROM cache").fetchone()
                    return int(row[0]) if row else 0
                except Exception:
                    pass
            return len(self._ram)

    def clear_ram(self):
        with self._lock:
            self._ram.clear()

    def close(self):
        with self._lock:
            if self._db is not None:
                try:
                    self._db.close()
                except Exception:
                    pass
                self._db = None

    def get_or_wait(self, key: str):
        if self.max_entries <= 0:
            return ("bypass", None)
        with self._lock:
            if key in self._ram:
                self._ram.move_to_end(key)
                return ("hit", self._ram[key])
            if self._db is not None:
                try:
                    row = self._db.execute(
                        "SELECT status, ctype, body FROM cache WHERE k = ?", (key,)
                    ).fetchone()
                    if row is not None:
                        val = (int(row[0]), str(row[1]), bytes(row[2]))
                        self._ram[key] = val
                        self._ram.move_to_end(key)
                        while len(self._ram) > self.ram_entries:
                            self._ram.popitem(last=False)
                        return ("hit", val)
                except Exception:
                    pass
            existing = self._inflight.get(key)
            if existing is not None:
                return ("wait", existing)
            ev = threading.Event()
            slot = (ev, [])
            self._inflight[key] = slot
            return ("owner", slot)

    def finish(self, key: str, result=None):
        with self._lock:
            slot = self._inflight.pop(key, None)
            if result is not None and self.max_entries > 0:
                status, ctype, body = result
                if status == 200:
                    self._ram[key] = result
                    self._ram.move_to_end(key)
                    while len(self._ram) > self.ram_entries:
                        self._ram.popitem(last=False)
                    if self._db is not None:
                        try:
                            now = time.time()
                            self._db.execute(
                                "INSERT OR REPLACE INTO cache(k, status, ctype, body, ts) VALUES(?, ?, ?, ?, ?)",
                                (key, status, ctype, sqlite3.Binary(body), now),
                            )
                            self._writes += 1
                            if self._writes % 200 == 0:
                                self._db.execute(
                                    "DELETE FROM cache WHERE k IN ("
                                    "SELECT k FROM cache ORDER BY ts DESC LIMIT -1 OFFSET ?)",
                                    (self.max_entries,),
                                )
                            self._db.commit()
                        except Exception:
                            pass
            if slot is not None:
                ev, box = slot
                if result is not None:
                    box.append(result)
                ev.set()


CACHE = TranslationCache(None, 0)


class _UpstreamPool:
    """Thread-local HTTP/1.1 keep-alive connections to local llama-server ports."""

    def __init__(self):
        self._local = threading.local()

    def get(self, port: int, timeout: float = 600.0) -> http.client.HTTPConnection:
        conns = getattr(self._local, "conns", None)
        if conns is None:
            conns = {}
            self._local.conns = conns
        conn = conns.get(port)
        if conn is None:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            conns[port] = conn
        return conn

    def drop(self, port: int):
        conns = getattr(self._local, "conns", None)
        if not conns:
            return
        conn = conns.pop(port, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


UPSTREAM_POOL = _UpstreamPool()


class Manager:
    def __init__(self, backend_port: int, initial_model: str = "0.8b",
                 parallel: int = 8, ctx: int = CTX, alias: str = ALIAS):
        self.backend_port = backend_port
        self.parallel = parallel
        self.ctx = ctx
        self.alias = alias
        self.lock = threading.Lock()
        self.model = None
        self.proc = None
        self.session = None  # (process, cache tag) of the current server; new object per spawn
        self.ready = False
        self.loading = False
        self.loading_model = None
        self.last_model = norm_model(initial_model) or "0.8b"

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def is_ready(self) -> bool:
        return self.is_running() and self.ready

    def status(self) -> dict:
        running = self.is_ready()
        out = {
            "running": running,
            "loading": self.loading,
            "loadingModel": self.loading_model if self.loading else None,
            "model": self.model if running else None,
            "lastModel": self.last_model,
            "pid": self.proc.pid if self.is_running() else None,
            "backendPort": self.backend_port,
            "alias": self.alias,
            "backend": LLAMA_BACKEND,
            "parallel": self.parallel,
            "kvType": LLAMA_KV_TYPE or "f16",
            "cacheEntries": CACHE.size(),
        }
        if FAST_MANAGER is not None and FAST_MANAGER is not self:
            out["fastModel"] = FAST_MANAGER.model if FAST_MANAGER.is_ready() else None
            out["fastAlias"] = FAST_ALIAS
        return out

    def _stop_locked(self):
        proc, self.proc = self.proc, None
        self.session = None
        self.ready = False
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

    def _spawn_locked(self, name: str):
        model_path = self._model_path(name)
        if LLAMA_SERVER is None or not Path(LLAMA_SERVER).is_file():
            raise RuntimeError("llama-server not found: pass --llama-server PATH, set "
                               "PLAMO_LLAMA_SERVER, put it on PATH, or install llama.cpp")
        cmd = [
            str(LLAMA_SERVER),
            "-m", str(model_path),
            "-c", str(self.ctx),
            "--port", str(self.backend_port),
            "--alias", self.alias,
            "--jinja",
            "--no-prefill-assistant",
            "--no-warmup",
            "--fit", "off",
            "--kv-unified",
            "--backend-sampling",
            "--samplers", "temperature",
            "--temp", "0",
            "--cache-ram", "512",
            "--prio", "2",
            "-ngl", str(LLAMA_NGL),
            "-np", str(self.parallel),
            "-b", str(LLAMA_BATCH_SIZE),
            "-ub", str(LLAMA_UBATCH_SIZE),
        ]
        if LLAMA_FLASH_ATTN:
            cmd.extend(["-fa", LLAMA_FLASH_ATTN])
        if LLAMA_KV_TYPE:
            cmd.extend(["-ctk", LLAMA_KV_TYPE, "-ctv", LLAMA_KV_TYPE])
        if LLAMA_SPLIT_MODE:
            cmd.extend(["-sm", LLAMA_SPLIT_MODE])
        console.log(f"モデル {name} を読み込んでいます…")
        tag = CACHE.model_tag(name, model_path)
        self.proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        threading.Thread(target=self._watch_server, args=(self.proc, name),
                         name="llama-log", daemon=True).start()
        self.session = (self.proc, tag)
        self.model = name
        self.last_model = name
        self.ready = False

    def _watch_server(self, proc, name: str):
        """Send llama-server output to its log file and report an unexpected exit."""
        server_log = console.ServerLog(HERE / f"llama-server-{self.backend_port}.log")
        server_log.drain(proc.stdout)
        code = proc.wait()
        time.sleep(0.5)  # Ctrl+C reaches the child first; let shutdown() clear self.proc
        if self.proc is not proc:
            return  # stopped, switched or restarted on purpose
        console.log(f"【異常】モデル {name} が予期せず停止しました (終了コード {code})。"
                    "次に翻訳すると自動で再起動を試みます。")
        for line in server_log.errors:
            console.log(f"  {line[:300]}")
        console.log(f"  詳しい記録: {server_log.path}")

    def _wait_health(self, timeout: float = 180.0) -> bool:
        started = time.time()
        deadline = started + timeout
        url = f"http://127.0.0.1:{self.backend_port}/health"
        while time.time() < deadline:
            if self.proc is None or self.proc.poll() is not None:
                return False
            try:
                with urllib.request.urlopen(url, timeout=2) as r:
                    if r.status == 200:
                        console.log(f"モデル {self.model} の準備ができました ({time.time() - started:.1f}秒)")
                        return True
            except Exception:
                time.sleep(0.25)
        console.log(f"【異常】モデル {self.model} が{timeout:.0f}秒たっても起動しません。")
        return False

    def _model_path(self, name: str) -> Path:
        folder, fname = _MODELS[name]
        return HERE / folder / fname

    def start_model(self, name: str) -> dict:
        canon = norm_model(name)
        if canon is None:
            raise ValueError(f"unknown model: {name!r} (expected 8b, 2b or 0.8b)")
        with self.lock:
            if not self._model_path(canon).exists():
                raise RuntimeError(f"model file not found: {self._model_path(canon)}")
            if self.is_ready() and self.model == canon:
                return {"switched": True, "already": True, **self.status()}
            self.loading = True
            self.loading_model = canon
            try:
                self._stop_locked()
                self._spawn_locked(canon)
                if not self._wait_health():
                    self._stop_locked()
                    raise RuntimeError("llama-server did not become healthy in time")
                self.ready = True
            finally:
                self.loading = False
                self.loading_model = None
            return {"switched": True, **self.status()}

    def restart(self) -> dict:
        with self.lock:
            cur = self.last_model or "0.8b"
            if not self._model_path(cur).exists():
                raise RuntimeError(f"model file not found: {self._model_path(cur)}")
            self.loading = True
            self.loading_model = cur
            try:
                self._stop_locked()
                self._spawn_locked(cur)
                if not self._wait_health():
                    self._stop_locked()
                    raise RuntimeError("llama-server did not become healthy in time")
                self.ready = True
            finally:
                self.loading = False
                self.loading_model = None
            return {"switched": True, **self.status()}

    def ensure_running(self) -> bool:
        if self.is_ready():
            return True
        if self.loading:
            with self.lock:
                return self.is_ready()
        try:
            self.start_model(self.last_model or "0.8b")
            return self.is_ready()
        except Exception:
            return False

    def stop(self) -> dict:
        with self.lock:
            if self.is_running():
                console.log(f"モデル {self.model} を停止しました")
            self._stop_locked()
            return self.status()

    def shutdown(self):
        with self.lock:
            self._stop_locked()


MANAGER = None       # primary manager (set in main())
FAST_MANAGER = None  # optional secondary fast manager (e.g. 2b for Chrome bursts)
BACKEND_PORT = None


def _prepare_translation_request(path_only: str, body: bytes):
    """Inject safe PLaMo defaults when omitted, pick target manager (primary vs fast),
    and compute a persistent cache key for non-streaming /v1/chat/completions.
    Returns (patched_body_bytes, target_manager, cache_key_or_None, session). Store a result
    under the key only while target_manager.session is still that session: otherwise a model
    switch happened and another model may have produced it.
    """
    target_mgr = MANAGER
    if not body or path_only not in ("/v1/chat/completions", "/v1/completions"):
        return body, target_mgr, None, None
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body, target_mgr, None, None
    if not isinstance(payload, dict):
        return body, target_mgr, None, None

    if FAST_MANAGER is not None and payload.get("model") == FAST_ALIAS:
        target_mgr = FAST_MANAGER

    changed = False
    if payload.get("stop") is None:
        payload["stop"] = list(DEFAULT_STOP)
        changed = True
    if payload.get("temperature") is None:
        payload["temperature"] = 0
        changed = True
    if path_only == "/v1/chat/completions" and payload.get("max_tokens") is None and payload.get("max_completion_tokens") is None:
        msgs = payload.get("messages")
        total_chars = 0
        if isinstance(msgs, list):
            for m in msgs:
                if isinstance(m, dict) and isinstance(m.get("content"), str):
                    total_chars += len(m["content"])
        if total_chars > 0:
            payload["max_tokens"] = min(4096, max(512, total_chars * 3))
            changed = True

    cache_key = None
    session = target_mgr.session if target_mgr is not None else None
    is_stream = bool(payload.get("stream"))
    if (
        path_only in ("/v1/chat/completions", "/v1/completions")
        and (payload.get("temperature", 0) == 0)
        and session
    ):
        if path_only == "/v1/chat/completions":
            key_obj = {
                "p": path_only,
                "s": is_stream,
                "m": session[1],
                "messages": payload.get("messages"),
                "chat_template_kwargs": payload.get("chat_template_kwargs"),
                "max_tokens": payload.get("max_tokens"),
                "stop": payload.get("stop"),
            }
        else:
            key_obj = {
                "p": path_only,
                "s": is_stream,
                "m": session[1],
                "prompt": payload.get("prompt"),
                "max_tokens": payload.get("max_tokens"),
                "stop": payload.get("stop"),
            }
        cache_key = hashlib.sha256(
            json.dumps(key_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

    if changed:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return body, target_mgr, cache_key, session



def _extract_sse_text(raw: bytes, use_chat: bool):
    """Extract concatenated text, finish_reason, and token-chunk count from cached SSE or JSON bytes."""
    text_parts = []
    finish_reason = None
    tokens = 0
    decoded = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    if "data:" in decoded:
        for line in decoded.split("\n"):
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            choices = obj.get("choices")
            if not choices:
                continue
            choice = choices[0]
            fr = choice.get("finish_reason")
            if fr:
                finish_reason = fr
            piece = (choice.get("delta") or {}).get("content") if use_chat else choice.get("text")
            if piece:
                text_parts.append(piece)
                tokens += 1
    else:
        try:
            obj = json.loads(decoded)
            choice = (obj.get("choices") or [{}])[0]
            finish_reason = choice.get("finish_reason")
            piece = (choice.get("message") or {}).get("content") if use_chat else choice.get("text")
            if piece:
                text_parts.append(piece)
                tokens = 1
        except Exception:
            pass
    return "".join(text_parts), finish_reason, tokens

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PLaMoManager/1.2"

    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        try:
            return super().handle_one_request()
        except ConnectionError:
            self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        try:
            return super().send_error(code, message, explain)
        except ConnectionError:
            self.close_connection = True

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, body, code, content_type, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    def _upstream_request(self, port: int, method: str, path: str, headers: dict, body: bytes | None):
        """Issue request via thread-local keep-alive HTTPConnection, retrying once on stale socket."""
        for attempt in (1, 2):
            conn = UPSTREAM_POOL.get(port, timeout=600.0)
            try:
                conn.request(method, path, body=body, headers=headers)
                return conn, conn.getresponse()
            except (http.client.RemoteDisconnected, http.client.CannotSendRequest,
                    http.client.BadStatusLine, ConnectionError, OSError):
                UPSTREAM_POOL.drop(port)
                if attempt == 2:
                    raise

    def _proxy(self, method):
        self._burst = None
        self._outcome = {"cancelled": True}  # replaced once a response is delivered
        try:
            self._proxy_request(method)
        finally:
            if self._burst is not None:
                console.ACTIVITY.end(self._burst, **self._outcome)

    def _begin_activity(self, path_only, body):
        if path_only not in ("/v1/chat/completions", "/v1/completions"):
            return
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if isinstance(payload, dict):
            self._burst = console.ACTIVITY.begin(*console.describe_request(payload))

    def _record_outcome(self, path_only, status, raw=b"", cached=False):
        if self._burst is None:
            return
        if status >= 400:
            detail = bytes(raw[:300]).decode("utf-8", "replace")
            self._outcome = {"error": f"HTTP {status} {detail}"}
        else:
            text, _, _ = _extract_sse_text(bytes(raw), path_only == "/v1/chat/completions")
            self._outcome = {"chars_out": len(text), "cached": cached}

    def _proxy_request(self, method):
        parsed = urllib.parse.urlsplit(self.path)
        path_only = parsed.path

        body = None
        if method in ("POST", "PUT", "PATCH"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            body = self.rfile.read(length) if length else None

        target_mgr = MANAGER
        cache_key = None
        cache_state = "bypass"
        cache_slot = None
        session = None
        original_body = body
        if method == "POST" and body:
            self._begin_activity(path_only, body)
            body, target_mgr, cache_key, session = _prepare_translation_request(path_only, original_body)

        if method == "POST" and path_only.startswith("/v1/") and target_mgr is not None and not target_mgr.is_ready():
            target_mgr.ensure_running()
            if original_body:  # the model may have changed while waiting: rebuild the key
                body, target_mgr, cache_key, session = _prepare_translation_request(path_only, original_body)

        if cache_key:
            cache_state, cache_slot = CACHE.get_or_wait(cache_key)
            if cache_state == "hit":
                status, ctype, cached_body = cache_slot
                self._send_bytes(cached_body, status, ctype, {"X-PLaMo-Cache": "HIT"})
                self._record_outcome(path_only, status, cached_body, cached=True)
                return
            if cache_state == "wait":
                ev, box = cache_slot
                ev.wait(timeout=600)
                if box:
                    status, ctype, cached_body = box[0]
                    self._send_bytes(cached_body, status, ctype, {"X-PLaMo-Cache": "COALESCED"})
                    self._record_outcome(path_only, status, cached_body, cached=True)
                    return
                cache_key = None
                cache_state = "bypass"

        port = target_mgr.backend_port if target_mgr is not None else BACKEND_PORT
        fwd_headers = {"Host": f"127.0.0.1:{port}", "Connection": "keep-alive"}
        for key, value in self.headers.items():
            low = key.lower()
            if low in ("host", "content-length", "connection", "keep-alive", "transfer-encoding"):
                continue
            fwd_headers[key] = value
        if body is not None:
            fwd_headers["Content-Length"] = str(len(body))

        resp = None
        drop_conn = False
        try:
            try:
                _conn, resp = self._upstream_request(port, method, self.path, fwd_headers, body)
                status, src_headers = resp.status, resp.headers
            except Exception as e:
                drop_conn = True
                self._outcome = {"error": f"モデルに接続できません ({e})"}
                if cache_state == "owner" and cache_key:
                    CACHE.finish(cache_key, None)
                    cache_state = "bypass"
                self._send_json(
                    {"error": {"message": f"model server is not reachable ({e}). "
                                          "It may be stopped or loading - check status or click Start."}},
                    503,
                )
                return

            content_type = src_headers.get("Content-Type", "application/octet-stream")
            length = src_headers.get("Content-Length")

            is_sse = "text/event-stream" in content_type.lower()
            if cache_state == "owner" and cache_key and not is_sse:
                raw = resp.read()
                same_model = target_mgr.session is session
                CACHE.finish(cache_key, (status, content_type, raw) if same_model else None)
                cache_state = "done"
                self._send_bytes(raw, status, content_type, {"X-PLaMo-Cache": "MISS"})
                self._record_outcome(path_only, status, raw)
                return

            record_sse = (cache_state == "owner" and cache_key is not None and is_sse and status == 200)
            if cache_state == "owner" and cache_key and not record_sse:
                CACHE.finish(cache_key, None)
                cache_state = "bypass"

            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Access-Control-Allow-Origin", "*")
            if record_sse:
                self.send_header("X-PLaMo-Cache", "MISS")
            if length is not None:
                self.send_header("Content-Length", length)
                self.end_headers()
                try:
                    while True:
                        chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(8192)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    self._record_outcome(path_only, status)
                except ConnectionError:
                    drop_conn = True
                    self.close_connection = True
            else:
                # Stream SSE over HTTP/1.1 chunked encoding so the client keeps its connection alive.
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                sse_buf = bytearray() if record_sse else None
                sse_ok = False
                try:
                    while True:
                        chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(8192)
                        if not chunk:
                            break
                        if sse_buf is not None:
                            if len(sse_buf) + len(chunk) <= 2 * 1024 * 1024:
                                sse_buf.extend(chunk)
                            else:
                                sse_buf = None
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    sse_ok = True
                    self._record_outcome(path_only, status, sse_buf or b"")
                except ConnectionError:
                    drop_conn = True
                    self.close_connection = True
                if record_sse:
                    if sse_ok and sse_buf and b"[DONE]" in sse_buf and target_mgr.session is session:
                        CACHE.finish(cache_key, (status, content_type, bytes(sse_buf)))
                    else:
                        CACHE.finish(cache_key, None)
                    cache_state = "done"
        finally:
            if cache_state == "owner" and cache_key:
                CACHE.finish(cache_key, None)
            if drop_conn:
                UPSTREAM_POOL.drop(port)
            elif resp is not None and not resp.isclosed():
                try:
                    resp.close()
                except Exception:
                    pass
                UPSTREAM_POOL.drop(port)

    def _write_sse_chunk(self, payload_obj):
        line = ("data: " + json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")) + "\n\n").encode("utf-8")
        self.wfile.write(f"{len(line):x}\r\n".encode("ascii") + line + b"\r\n")
        self.wfile.flush()

    def _handle_translate_batch(self):
        obj = self._read_json()
        if not isinstance(obj, dict):
            self._send_json({"error": {"message": "invalid JSON body"}}, 400)
            return
        chunks = obj.get("chunks")
        if not isinstance(chunks, list) or not chunks or not all(isinstance(c, str) for c in chunks):
            self._send_json({"error": {"message": "chunks must be a non-empty list of strings"}}, 400)
            return

        target = str(obj.get("target") or "ja")
        form = str(obj.get("form") or "auto")
        model = str(obj.get("model") or ALIAS)
        req_conc = obj.get("concurrency")
        try:
            req_conc = int(req_conc) if req_conc is not None else 48
        except (TypeError, ValueError):
            req_conc = 48

        target_mgr = FAST_MANAGER if (FAST_MANAGER is not None and model == FAST_ALIAS) else MANAGER
        if target_mgr is not None and not target_mgr.is_ready():
            target_mgr.ensure_running()
        if target_mgr is not None and not target_mgr.is_ready():
            self._send_json({"error": {"message": "model server is not reachable. Check status or click Start."}}, 503)
            return

        use_chat = (target == "ja" and form != "auto")
        endpoint = "/v1/chat/completions" if use_chat else "/v1/completions"
        port = target_mgr.backend_port if target_mgr is not None else BACKEND_PORT
        server_slots = max(1, getattr(target_mgr, "parallel", 1) or 1)
        max_cap = max(1, server_slots - 4) if server_slots > 8 else server_slots
        workers = min(len(chunks), max(1, min(req_conc, max_cap)))

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        out_q: queue.Queue = queue.Queue()
        cancel_ev = threading.Event()
        conn_lock = threading.Lock()
        active_conns = set()

        def close_active_conns():
            with conn_lock:
                conns = list(active_conns)
                active_conns.clear()
            for c in conns:
                try:
                    c.close()
                except Exception:
                    pass

        def run_chunk(idx: int, text: str):
            if cancel_ev.is_set():
                return
            max_tokens = min(8192, max(512, len(text) * 2))
            if use_chat:
                req_obj = {
                    "model": model,
                    "messages": [{"role": "user", "content": text}],
                    "chat_template_kwargs": {"target_lang": "ja", "form": form},
                    "temperature": 0,
                    "max_tokens": max_tokens,
                    "stop": list(DEFAULT_STOP),
                    "stream": True,
                }
            else:
                prompt = (
                    "<|plamo:tag|>dataset<|plamo:msg|>translation"
                    "<|plamo:tag|>input<|plamo:msg|>" + text
                    + "<|plamo:tag|>output<|plamo:key|>lang<|plamo:val|>" + target + "<|plamo:msg|>"
                )
                req_obj = {
                    "model": model,
                    "prompt": prompt,
                    "temperature": 0,
                    "max_tokens": max_tokens,
                    "stop": list(DEFAULT_STOP),
                    "stream": True,
                }

            raw_body = json.dumps(req_obj, ensure_ascii=False).encode("utf-8")
            patched_body, _, cache_key, session = _prepare_translation_request(endpoint, raw_body)
            cache_state = "bypass"
            if cache_key:
                cache_state, cache_slot = CACHE.get_or_wait(cache_key)
                if cache_state == "hit":
                    _, _, cached_bytes = cache_slot
                    full_text, fr, ntok = _extract_sse_text(cached_bytes, use_chat)
                    out_q.put({"i": idx, "d": full_text, "done": True, "cached": True, "finish_reason": fr, "n": ntok})
                    return
                if cache_state == "wait":
                    ev, box = cache_slot
                    while not ev.wait(timeout=0.25):
                        if cancel_ev.is_set():
                            return
                    if box:
                        _, _, cached_bytes = box[0]
                        full_text, fr, ntok = _extract_sse_text(cached_bytes, use_chat)
                        out_q.put({"i": idx, "d": full_text, "done": True, "cached": True, "finish_reason": fr, "n": ntok})
                        return
                    cache_key = None
                    cache_state = "bypass"

            conn = None
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=600)
                with conn_lock:
                    if cancel_ev.is_set():
                        conn.close()
                        return
                    active_conns.add(conn)
                conn.request(
                    "POST",
                    endpoint,
                    body=patched_body,
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                        "Content-Length": str(len(patched_body)),
                    },
                )
                resp = conn.getresponse()
                ctype = resp.headers.get("Content-Type", "text/event-stream")
                if resp.status != 200:
                    err_raw = resp.read().decode("utf-8", errors="replace")
                    msg = f"HTTP {resp.status}"
                    try:
                        ed = json.loads(err_raw)
                        if isinstance(ed, dict) and isinstance(ed.get("error"), dict) and ed["error"].get("message"):
                            msg = ed["error"]["message"]
                    except Exception:
                        pass
                    out_q.put({"i": idx, "error": msg})
                    return

                record_sse = (cache_state == "owner" and cache_key is not None)
                sse_buf = bytearray() if record_sse else None
                utf8_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
                text_buf = ""
                delta_parts = []
                delta_chars = 0
                delta_toks = 0
                finish_reason = None
                last_push = time.monotonic()

                def flush_delta():
                    nonlocal delta_chars, delta_toks, last_push
                    if delta_parts:
                        out_q.put({"i": idx, "d": "".join(delta_parts), "n": delta_toks})
                        delta_parts.clear()
                        delta_chars = 0
                        delta_toks = 0
                        last_push = time.monotonic()

                def consume_lines(final=False):
                    nonlocal text_buf, delta_chars, delta_toks, finish_reason
                    while True:
                        nl = text_buf.find("\n")
                        if nl == -1:
                            if not final or not text_buf:
                                break
                            line = text_buf
                            text_buf = ""
                        else:
                            line = text_buf[:nl]
                            text_buf = text_buf[nl + 1:]
                        line = line.rstrip("\r")
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        try:
                            ev_obj = json.loads(payload)
                        except Exception:
                            continue
                        choices = ev_obj.get("choices")
                        if not choices:
                            continue
                        choice = choices[0]
                        fr = choice.get("finish_reason")
                        if fr:
                            finish_reason = fr
                        piece = (choice.get("delta") or {}).get("content") if use_chat else choice.get("text")
                        if piece:
                            delta_parts.append(piece)
                            delta_chars += len(piece)
                            delta_toks += 1

                while not cancel_ev.is_set():
                    raw_chunk = resp.read1(16384) if hasattr(resp, "read1") else resp.read(8192)
                    if not raw_chunk:
                        break
                    if sse_buf is not None:
                        if len(sse_buf) + len(raw_chunk) <= 2 * 1024 * 1024:
                            sse_buf.extend(raw_chunk)
                        else:
                            sse_buf = None
                    text_buf += utf8_dec.decode(raw_chunk, final=False)
                    consume_lines(False)
                    if delta_chars >= 24 or (delta_parts and (time.monotonic() - last_push) >= 0.08):
                        flush_delta()

                if cancel_ev.is_set():
                    return

                text_buf += utf8_dec.decode(b"", final=True)
                consume_lines(True)
                final_delta = "".join(delta_parts) if delta_parts else ""
                if record_sse:
                    if sse_buf and b"[DONE]" in sse_buf and target_mgr.session is session:
                        CACHE.finish(cache_key, (200, ctype, bytes(sse_buf)))
                    else:
                        CACHE.finish(cache_key, None)
                    cache_state = "done"
                done_msg = {"i": idx, "done": True, "finish_reason": finish_reason}
                if final_delta:
                    done_msg["d"] = final_delta
                if delta_toks:
                    done_msg["n"] = delta_toks
                out_q.put(done_msg)
            except Exception as e:
                if not cancel_ev.is_set():
                    out_q.put({"i": idx, "error": str(e)})
            finally:
                if cache_state == "owner" and cache_key:
                    CACHE.finish(cache_key, None)
                if conn is not None:
                    with conn_lock:
                        active_conns.discard(conn)
                    try:
                        conn.close()
                    except Exception:
                        pass

        pending = {i: console.ACTIVITY.begin(target, len(text)) for i, text in enumerate(chunks)}
        chars_out = [0] * len(chunks)
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            for i, text in enumerate(chunks):
                pool.submit(run_chunk, i, text)

            completed = 0
            total = len(chunks)
            while completed < total:
                try:
                    ev = out_q.get(timeout=0.5)
                except queue.Empty:
                    if cancel_ev.is_set():
                        break
                    continue
                chars_out[ev["i"]] += len(ev.get("d") or "")
                if "error" in ev:
                    console.ACTIVITY.end(pending.pop(ev["i"]), error=ev["error"])
                    cancel_ev.set()
                    close_active_conns()
                    try:
                        self._write_sse_chunk(ev)
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except ConnectionError:
                        self.close_connection = True
                    return
                if ev.get("done"):
                    completed += 1
                    console.ACTIVITY.end(pending.pop(ev["i"]), chars_out[ev["i"]], cached=bool(ev.get("cached")))
                try:
                    self._write_sse_chunk(ev)
                except ConnectionError:
                    self.close_connection = True
                    cancel_ev.set()
                    close_active_conns()
                    return

            try:
                self._write_sse_chunk({"all_done": True})
                done_frame = b"data: [DONE]\n\n"
                self.wfile.write(f"{len(done_frame):x}\r\n".encode("ascii") + done_frame + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except ConnectionError:
                self.close_connection = True
        finally:
            for burst in pending.values():
                console.ACTIVITY.end(burst, cancelled=True)
            cancel_ev.set()
            close_active_conns()
            pool.shutdown(wait=False, cancel_futures=True)

    _STATIC = {
        "/": ("webui/index.html", "text/html; charset=utf-8"),
        "/index.html": ("webui/index.html", "text/html; charset=utf-8"),
    }
    _PROXY_GET_PREFIXES = ("/v1/", "/health", "/props", "/slots", "/models")
    _PROXY_POST_PREFIXES = ("/v1/", "/completion", "/slot_save", "/slot_restore", "/slot_erase")

    def _base_prefix(self) -> str:
        return ""

    def do_GET(self):
        path_only = urllib.parse.urlsplit(self.path).path
        if path_only in self._STATIC:
            rel, ctype = self._STATIC[path_only]
            try:
                data = (HERE / rel).read_bytes()
            except OSError:
                self._send_json({"error": {"message": "not found"}}, 404)
                return
            self._send_bytes(data, 200, ctype)
            return
        if path_only == "/manifest.webmanifest":
            self._send_bytes(build_manifest(self._base_prefix()), 200, "application/manifest+json; charset=utf-8")
            return
        if path_only == "/icon.svg":
            self._send_bytes(_ICON_SVG, 200, "image/svg+xml")
            return
        if path_only == "/favicon.ico":
            self.send_response(204); self.send_header("Content-Length", "0"); self.end_headers(); return
        if path_only == "/api/status":
            self._send_json(MANAGER.status()); return
        if any(path_only.startswith(p) for p in self._PROXY_GET_PREFIXES):
            self._proxy("GET"); return
        self._send_json({"error": {"message": "not found"}}, 404)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Accept")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        path_only = urllib.parse.urlsplit(self.path).path
        if path_only == "/api/switch":
            obj = self._read_json()
            if obj is None:
                self._send_json({"error": {"message": "invalid JSON body"}}, 400); return
            try:
                self._send_json(MANAGER.start_model(obj.get("model")))
            except ValueError as e:
                self._send_json({"error": {"message": str(e)}}, 400)
            except RuntimeError as e:
                self._send_json({"error": {"message": str(e)}}, 500)
            return
        if path_only == "/api/restart":
            try:
                self._send_json(MANAGER.restart())
            except ValueError as e:
                self._send_json({"error": {"message": str(e)}}, 400)
            except RuntimeError as e:
                self._send_json({"error": {"message": str(e)}}, 500)
            return
        if path_only == "/api/stop":
            self._send_json(MANAGER.stop()); return
        if path_only == "/api/translate_batch":
            self._handle_translate_batch(); return
        if any(path_only.startswith(p) for p in self._PROXY_POST_PREFIXES):
            self._proxy("POST"); return
        self._send_json({"error": {"message": "not found"}}, 404)


_NOT_FOUND_BODY = b'{"error":{"message":"File Not Found","type":"not_found_error","code":404}}'


class GateHandler(Handler):
    """Public listener with sliding 180-day HttpOnly cookie, Bearer auth, and CORS preflight."""

    def version_string(self):
        return "nginx"

    def _base_prefix(self) -> str:
        return GATE_PATH or ""

    def _cookie_header(self, expected: str) -> str:
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        host = (self.headers.get("Host") or "").lower()
        secure_flag = "; Secure" if (proto == "https" or ".ts.net" in host) else ""
        cookie_path = GATE_PATH if GATE_PATH else "/"
        return (
            f"plamo_session={expected}; Path={cookie_path}; HttpOnly"
            f"{secure_flag}; SameSite=Lax; Max-Age=15552000"
        )

    def send_response(self, code, message=None):
        super().send_response(code, message)
        cookie = getattr(self, "_set_cookie", None)
        if cookie:
            self.send_header("Set-Cookie", cookie)
            self._set_cookie = None

    def _deny(self):
        self.send_response(404)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(_NOT_FOUND_BODY)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(_NOT_FOUND_BODY)

    def _authorized(self):
        parsed = urllib.parse.urlsplit(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        token_in_url = params.get("token", [""])[0]
        auth = self.headers.get("Authorization", "")
        bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        cookie_token = ""
        try:
            jar = SimpleCookie()
            jar.load(self.headers.get("Cookie", ""))
            morsel = jar.get("plamo_session")
            if morsel:
                cookie_token = morsel.value
        except Exception:
            pass
        expected = hashlib.sha256(GATE_TOKEN.encode("utf-8")).hexdigest()
        if secrets.compare_digest(token_in_url, GATE_TOKEN):
            self._set_cookie = self._cookie_header(expected)
            if self.command == "GET":
                clean_path = parsed.path if parsed.path != "/" else "/"
                if GATE_PATH and not clean_path.startswith(GATE_PATH):
                    clean_path = GATE_PATH + clean_path
                other_params = {k: v for k, v in params.items() if k != "token"}
                qs = urllib.parse.urlencode(other_params, doseq=True)
                loc = f"{clean_path}?{qs}" if qs else clean_path
                self.send_response(302)
                self.send_header("Location", loc)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return "redirect"
            return True
        if secrets.compare_digest(bearer, GATE_TOKEN):
            return True
        if secrets.compare_digest(cookie_token, expected):
            self._set_cookie = self._cookie_header(expected)
            return True
        return False

    def _check(self, method):
        result = self._authorized()
        if result == "redirect":
            return
        if result is True:
            if GATE_PATH and self.path.startswith(GATE_PATH):
                self.path = self.path[len(GATE_PATH):] or "/"
            return method()
        self._deny()

    def do_GET(self):     self._check(lambda: super(GateHandler, self).do_GET())
    def do_POST(self):    self._check(lambda: super(GateHandler, self).do_POST())
    def do_HEAD(self):    self._check(lambda: super(GateHandler, self).do_HEAD())
    def do_OPTIONS(self): super(GateHandler, self).do_OPTIONS()

    def handle_one_request(self):
        try:
            return super().handle_one_request()
        except ConnectionError:
            self.close_connection = True


def _env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if val is None or not val.strip():
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


def main():
    global MANAGER, FAST_MANAGER, BACKEND_PORT, GATE_TOKEN, GATE_HOST, GATE_PORT, GATE_PATH
    global LLAMA_SERVER, LLAMA_BACKEND, LLAMA_PARALLEL, LLAMA_NGL
    global LLAMA_FLASH_ATTN, LLAMA_KV_TYPE, LLAMA_BATCH_SIZE, LLAMA_UBATCH_SIZE, LLAMA_SPLIT_MODE
    global CACHE_MAX_ENTRIES, CACHE

    ap = argparse.ArgumentParser(description="PLaMo 3 Translate local model manager")
    ap.add_argument("--model", default="0.8b", help="initial model to load: 0.8b (default) | 2b | 8b")
    ap.add_argument("--port", type=int, default=8000, help="local UI/API port (default 8000, no token needed)")
    ap.add_argument("--backend-port", type=int, default=8001, help="internal llama-server port (default 8001)")
    ap.add_argument("--fast-model", default=os.environ.get("PLAMO_FAST_MODEL") or None,
                    help="optional secondary fast model (e.g. 2b) exposed as plamo-3-translate-fast")
    ap.add_argument("--fast-port", type=int, default=_env_int("PLAMO_FAST_PORT", 8002),
                    help="internal port for optional fast model (default 8002)")
    ap.add_argument("--fast-parallel", type=int, default=_env_int("PLAMO_FAST_PARALLEL", 8),
                    help="parallel slots for optional fast model (default 8)")
    ap.add_argument("--public-port", type=int, default=8445, help="local token-gated port for Tailscale Funnel (default 8445)")
    ap.add_argument("--public-host", default="0.0.0.0", help="bind address of the public listener (default 0.0.0.0)")
    ap.add_argument("--token", default=None, help="override the access token (otherwise read/generated in .plamo_access_token)")
    ap.add_argument("--public-path", default="/plamo", help="external path prefix used by Tailscale Funnel")
    ap.add_argument("--llama-server", default=None, help="path to llama-server(.exe); overrides PLAMO_LLAMA_SERVER and PATH")
    ap.add_argument("--parallel", "-np", type=int, default=_env_int("PLAMO_PARALLEL", 64), help="llama-server parallel slots (default 64)")
    ap.add_argument("--ngl", type=int, default=_env_int("PLAMO_NGL", 99), help="GPU layers to offload (default 99)")
    ap.add_argument("--flash-attn", default=os.environ.get("PLAMO_FLASH_ATTN", "on"), help="Flash Attention mode: on|off|auto (default on)")
    ap.add_argument("--kv-type", default=os.environ.get("PLAMO_KV_TYPE", "q8_0"), help="KV cache type: q8_0 (default) | f16 | ''")
    ap.add_argument("--batch-size", type=int, default=_env_int("PLAMO_BATCH", 2048), help="llama-server logical batch size (default 2048)")
    ap.add_argument("--ubatch-size", type=int, default=_env_int("PLAMO_UBATCH", 1024), help="llama-server physical ubatch size (default 1024)")
    ap.add_argument("--split-mode", default=os.environ.get("PLAMO_SPLIT_MODE", "none"), help="llama-server multi-GPU split mode (default none)")
    ap.add_argument("--cache-size", type=int, default=_env_int("PLAMO_CACHE_SIZE", 50000), help="SQLite LRU cache max entries (default 50000, 0 disables)")
    args = ap.parse_args()
    console.setup()

    LLAMA_PARALLEL = max(1, args.parallel)
    LLAMA_NGL = args.ngl
    LLAMA_FLASH_ATTN = args.flash_attn
    LLAMA_KV_TYPE = args.kv_type.strip() if args.kv_type else ""
    LLAMA_BATCH_SIZE = max(128, args.batch_size)
    LLAMA_UBATCH_SIZE = max(128, args.ubatch_size)
    LLAMA_SPLIT_MODE = args.split_mode
    CACHE_MAX_ENTRIES = max(0, args.cache_size)
    CACHE = TranslationCache(CACHE_DB_FILE if CACHE_MAX_ENTRIES > 0 else None, CACHE_MAX_ENTRIES)

    for name, (folder, fname) in _MODELS.items():  # record today's files before any can be replaced
        if (HERE / folder / fname).is_file():
            CACHE.model_tag(name, HERE / folder / fname)

    LLAMA_SERVER = find_llama_server(args.llama_server)
    LLAMA_BACKEND = detect_llama_backend(LLAMA_SERVER)
    if LLAMA_SERVER:
        console.log(f"llama-server: {LLAMA_SERVER} (backend: {LLAMA_BACKEND}, -np {LLAMA_PARALLEL}, -ngl {LLAMA_NGL}, -fa {LLAMA_FLASH_ATTN}, kv={LLAMA_KV_TYPE or 'f16'})")
    else:
        console.log("【異常】llama-server が見つかりません。")

    ports_to_check = [args.port] + ([args.public_port] if args.public_port and args.public_port != args.port else [])
    for port in ports_to_check:
        occupied = False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1):
                occupied = True
        except urllib.error.HTTPError:
            occupied = True
        except urllib.error.URLError:
            pass
        if occupied:
            raise SystemExit(f"[manager] port {port} is already serving HTTP. Stop that process first.")

    GATE_TOKEN = load_or_create_token(args.token)
    GATE_HOST, GATE_PORT, GATE_PATH = args.public_host, args.public_port, args.public_path
    BACKEND_PORT = args.backend_port
    MANAGER = Manager(BACKEND_PORT, initial_model=args.model, parallel=LLAMA_PARALLEL, ctx=CTX, alias=ALIAS)
    if args.fast_model:
        FAST_MANAGER = Manager(args.fast_port, initial_model=args.fast_model,
                               parallel=max(1, args.fast_parallel), ctx=16384, alias=FAST_ALIAS)

    def _shutdown_all():
        MANAGER.shutdown()
        if FAST_MANAGER is not None:
            FAST_MANAGER.shutdown()
        CACHE.close()

    atexit.register(_shutdown_all)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    public_server = None
    if GATE_PORT:
        public_server = ThreadingHTTPServer((GATE_HOST, GATE_PORT), GateHandler)
        threading.Thread(target=public_server.serve_forever, name="public-gate", daemon=True).start()

    def _boot_models():
        try:
            MANAGER.start_model(args.model)
        except Exception as e:
            console.log(f"【異常】モデルを読み込めませんでした: {e}")
        if FAST_MANAGER is not None:
            try:
                FAST_MANAGER.start_model(args.fast_model)
            except Exception as e:
                console.log(f"【異常】高速用モデルを読み込めませんでした: {e}")

    threading.Thread(target=_boot_models, name="initial-model-load", daemon=True).start()

    console.log(f"翻訳画面: http://127.0.0.1:{args.port}/  (保存済みの訳 {CACHE.size():,}件)")
    if public_server:
        console.log(f"外部公開用: http://<host>:{GATE_PORT}/?token={GATE_TOKEN}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console.log("終了しています…")
    finally:
        if public_server:
            public_server.shutdown()
        _shutdown_all()


if __name__ == "__main__":
    main()

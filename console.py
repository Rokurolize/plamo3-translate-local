"""Human-readable console output for manager.py (standard library only).

The console window shows one line per translation plus model state changes.
llama-server's own verbose output goes to a size-capped log file instead.
"""
import re
import sys
import threading
import time
from collections import deque
from pathlib import Path

IDLE_SECONDS = 0.8          # a burst of requests ends after this much silence
LIVE_AFTER_SECONDS = 1.0    # show the in-place progress line for longer bursts
LOG_MAX_BYTES = 2 * 1024 * 1024

_LANGS = {"ja": "日本語へ", "en": "英語へ", "auto": "自動判定"}
_RAW_INPUT = re.compile(r"<\|plamo:tag\|>input.*?<\|plamo:msg\|>(.*?)<\|plamo:tag\|>output", re.S)
_RAW_TARGET = re.compile(r"<\|plamo:tag\|>output.*?lang<\|plamo:val\|>([\w-]+)", re.S)
_SYS_TARGET = re.compile(r"target_lang\s*=\s*([\w-]+)")

_lock = threading.RLock()
_live_width = 0


def setup():
    """Never let an unencodable character raise when output is redirected."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def _write(text):
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except (OSError, ValueError, AttributeError):
        pass  # console closed: logging must never break a translation


def _clear_live():
    global _live_width
    if _live_width:
        _write("\r" + " " * _live_width + "\r")
        _live_width = 0


def log(message):
    with _lock:
        _clear_live()
        _write(f"{time.strftime('%H:%M:%S')}  {message}\n")


def _live(message):
    global _live_width
    with _lock:
        _clear_live()
        _write(message)
        _live_width = sum(2 if ord(c) > 0x2E7F or c == "…" else 1 for c in message)


def describe_request(payload):
    """Return (target language, source character count) of a completion request."""
    target, chars = "auto", 0
    prompt = payload.get("prompt")
    if isinstance(prompt, str):
        source = _RAW_INPUT.search(prompt)
        lang = _RAW_TARGET.search(prompt)
        chars = len(source.group(1) if source else prompt)
        target = lang.group(1) if lang else target
    messages = payload.get("messages")
    for msg in messages if isinstance(messages, list) else []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, str):
            continue
        if msg.get("role") == "system":
            lang = _SYS_TARGET.search(content)
            target = lang.group(1) if lang else target
        else:
            chars += len(content)
    kwargs = payload.get("chat_template_kwargs")
    if isinstance(kwargs, dict) and kwargs.get("target_lang"):
        target = str(kwargs["target_lang"])
    return target, chars


class _Burst:
    def __init__(self):
        self.started = self.last = time.monotonic()
        self.total = self.finished = self.cached = self.cancelled = self.failed = 0
        self.chars_in = self.chars_out = 0
        self.error = None


class Activity:
    """Groups requests per target language so one page is one line, not hundreds."""

    def __init__(self):
        self._bursts = {}
        self._cond = threading.Condition()
        self._thread = None

    def begin(self, target, chars):
        # The language comes from the client: keep control characters off the console.
        target = re.sub(r"[^\w-]", "", str(target))[:12] or "auto"
        with self._cond:
            burst = self._bursts.get(target)
            if burst is None:
                burst = self._bursts[target] = _Burst()
            burst.total += 1
            burst.chars_in += chars
            burst.last = time.monotonic()
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="console", daemon=True)
                self._thread.start()
            self._cond.notify()
        return burst

    def end(self, burst, chars_out=0, cached=False, error=None, cancelled=False):
        with self._cond:
            burst.finished += 1
            burst.chars_out += chars_out
            burst.last = time.monotonic()
            if error is not None:
                burst.failed += 1
                burst.error = error
            elif cancelled:
                burst.cancelled += 1
            elif cached:
                burst.cached += 1

    def _run(self):
        while True:
            with self._cond:
                while not self._bursts:
                    self._cond.wait()
                now = time.monotonic()
                done = [t for t, b in self._bursts.items()
                        if b.finished >= b.total and now - b.last >= IDLE_SECONDS]
                lines = [summary(t, self._bursts.pop(t)) for t in done]
                live = [f"{_LANGS.get(t, t)} {b.finished}/{b.total}件 {now - b.started:.0f}秒"
                        for t, b in self._bursts.items()
                        if b.finished < b.total and now - b.started >= LIVE_AFTER_SECONDS]
            for line in lines:
                log(line)
            if live and sys.stdout is not None and sys.stdout.isatty():
                _live("翻訳中… " + " / ".join(live[:2]))
            time.sleep(0.25)


def summary(target, burst):
    seconds = max(0.0, burst.last - burst.started)
    ok = burst.total - burst.failed - burst.cancelled
    state = "翻訳失敗" if burst.failed else "翻訳中断" if not ok else "翻訳完了"
    text = f"{state}  {_LANGS.get(target, target)}  原文{burst.chars_in:,}字"
    if burst.chars_out:
        text += f" → 訳文{burst.chars_out:,}字"
    text += f"  {seconds:.1f}秒"
    notes = []
    if burst.total > 1:
        notes.append(f"{burst.total}件に分割")
    if burst.cached:
        notes.append("保存済みの訳を使用" if burst.cached == burst.total
                     else f"うち{burst.cached}件は保存済みの訳")
    if burst.cancelled and ok:
        notes.append(f"{burst.cancelled}件中断")
    if burst.failed:
        notes.append(f"{burst.failed}件失敗")
    if notes:
        text += f"  ({'、'.join(notes)})"
    if burst.error:
        # Error text can echo request content: drop control characters.
        reason = "".join(c if c.isprintable() else " " for c in str(burst.error))
        text += "\n          原因: " + " ".join(reason.split())[:300]
    return text


class ServerLog:
    """Drains a child's output into a log file capped at LOG_MAX_BYTES (+ one .old)."""

    def __init__(self, path):
        self.path = Path(path)
        self.old_path = self.path.with_name(self.path.stem + ".old.log")
        self.errors = deque(maxlen=3)

    def _rotate(self):
        try:
            self.path.replace(self.old_path)
        except OSError:
            pass  # missing, or held open by a viewer: it is truncated below
        return open(self.path, "wb", buffering=0)

    def drain(self, stream):
        """Copy until EOF. Always keeps reading: a full pipe would freeze the server."""
        out, size = None, 0
        try:
            out = self._rotate()
        except OSError:
            pass
        for line in iter(stream.readline, b""):
            text = line.decode("utf-8", "replace").strip()
            if re.match(r"[\d.]+ E ", text):
                self.errors.append(text.split(" E ", 1)[1].strip())
            if out is None:
                continue
            try:
                if size + len(line) > LOG_MAX_BYTES:
                    out.close()
                    out, size = self._rotate(), 0
                out.write(line)
                size += len(line)
            except (OSError, ValueError):
                out = None
        stream.close()
        if out is not None:
            out.close()


ACTIVITY = Activity()

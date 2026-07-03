"""
UnamOS Clipboard AI
Watches the clipboard for content that can be enhanced by Claude.
Provides:
  - get_clipboard()  / set_clipboard(text): read and write clipboard
  - transform(instruction): Claude rewrites clipboard content in-place
  - watch(cb): background loop that calls cb(text) when content changes

Voice triggers (handled via daemon.process_voice → clipboard context):
  "summarize this" → summarise clipboard
  "translate this to spanish" → translate clipboard
  "fix the grammar" → grammar-correct clipboard
  "make this an email" → rewrite clipboard as formal email
  "shorter" / "longer" / "bullet points" → reformat clipboard
"""
import asyncio
import logging
import subprocess
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

POLL_INTERVAL = 1.0   # clipboard poll frequency (seconds)
MIN_CHARS = 10        # ignore clipboard content shorter than this


def get_clipboard() -> str:
    """Read current clipboard text."""
    try:
        r = subprocess.run(["pbpaste"], capture_output=True, text=True)
        return r.stdout or ""
    except Exception:
        return ""


def set_clipboard(text: str):
    """Write text to clipboard."""
    try:
        subprocess.run(["pbcopy"], input=text.encode(), check=True)
    except Exception as e:
        log.warning("pbcopy failed: %s", e)


def transform_clipboard(instruction: str, current_text: str = None) -> str:
    """
    Send clipboard content to Claude with an instruction.
    Returns the transformed text (also writes it back to clipboard).
    """
    text = current_text or get_clipboard()
    if not text.strip():
        return ""

    claude_bin = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    prompt = f"""{instruction}

--- CONTENT ---
{text}

--- RULES ---
Return ONLY the transformed content. No explanation, no preamble, no markdown fences.
Preserve the general length unless the instruction explicitly says shorter/longer.
"""
    try:
        import os
        env = dict(os.environ)
        env["CLAUDE_DISABLE_DESKTOP"] = "1"
        r = subprocess.run(
            [claude_bin, "-p", prompt],
            capture_output=True, text=True, timeout=30,
            cwd="/tmp", env=env,
        )
        result = r.stdout.strip()
        if result:
            set_clipboard(result)
            log.info("Clipboard transformed (%d→%d chars)", len(text), len(result))
        return result
    except subprocess.TimeoutExpired:
        log.warning("Clipboard AI timed out")
        return text
    except Exception as e:
        log.warning("Clipboard AI error: %s", e)
        return text


class ClipboardWatcher:
    """
    Background watcher: fires callback when clipboard text changes.
    Used to give Claude real-time clipboard context.
    """

    def __init__(self, on_change=None):
        self._on_change = on_change
        self._last = ""

    async def run(self):
        log.info("Clipboard watcher started")
        while True:
            try:
                current = get_clipboard()
                if current != self._last and len(current) >= MIN_CHARS:
                    self._last = current
                    if self._on_change:
                        self._on_change(current)
            except Exception:
                pass
            await asyncio.sleep(POLL_INTERVAL)

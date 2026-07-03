"""
ThinkPause — fires when the user stops typing in a code editor for N seconds.

Uses `ioreg -c IOHIDSystem` to read HID idle time (milliseconds since last input).
When VSCode / Windsurf / iTerm2 is frontmost AND idle >= PAUSE_THRESHOLD,
grabs the current clipboard (likely contains code context the user just copied)
and pre-fetches a Claude answer, delivering it as a notification before the
user has even opened a browser tab to search.

Design principle: answers the question the user is about to ask, not the one
they already typed.
"""
import asyncio
import logging
import re
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

PAUSE_THRESHOLD   = 50        # seconds of HID idle
COOLDOWN          = 5 * 60    # 5 min before firing again for same app
CODE_APPS         = {"visual studio code", "windsurf", "cursor", "iterm2", "terminal", "xcode"}
CLIP_MIN_CHARS    = 30        # ignore clipboard shorter than this
CLIP_MAX_CHARS    = 800       # truncate to keep Claude prompt fast

_last_fired: float = 0


async def _get_hid_idle_seconds() -> float:
    """Returns seconds since last HID (keyboard/mouse) event."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ioreg", "-c", "IOHIDSystem",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=4)
        m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', stdout.decode())
        if m:
            return int(m.group(1)) / 1_000_000_000   # nanoseconds → seconds
    except Exception:
        pass
    return 0


async def _get_frontmost_app() -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript", "-e",
            'tell application "System Events" to get name of first application process whose frontmost is true',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=3)
        return stdout.decode().strip().lower()
    except Exception:
        return ""


async def _get_clipboard() -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            "pbpaste",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=2)
        return stdout.decode().strip()
    except Exception:
        return ""


async def _deliver(message: str):
    """Push message to overlay pill — no audio."""
    try:
        Path.home().joinpath(".mjai", ".pending_overlay").write_text(
            f"blue|{message[:160]}"
        )
    except Exception as e:
        log.debug("ThinkPause overlay write failed: %s", e)


async def _ask_claude(context: str) -> str:
    claude_bin = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    prompt = f"""A developer just paused mid-coding. Their clipboard contains:

{context}

What are they most likely stuck on or trying to figure out? Give a 1-2 sentence answer or hint that would unblock them. Be specific to the code/content above.
If the clipboard doesn't look like code or a technical concept, say "Nothing useful in clipboard — ignore this."
Plain text only, max 50 words."""

    try:
        import os
        env = dict(os.environ)
        env["CLAUDE_DISABLE_DESKTOP"] = "1"
        proc = await asyncio.create_subprocess_exec(
            claude_bin, "-p", prompt,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd="/tmp",
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=25)
        return stdout.decode().strip()
    except Exception as e:
        log.debug("ThinkPause Claude call failed: %s", e)
        return ""


class ThinkPauseWatcher:
    """
    Async background watcher. Monitors HID idle time + frontmost app.
    When a coding pause is detected, pre-fetches a Claude hint.
    """

    def __init__(self):
        self._last_fired: float = 0
        self._armed = True     # becomes False during cooldown

    async def run(self):
        log.info("ThinkPause watcher started (fires after %ds idle in code editor)", PAUSE_THRESHOLD)
        while True:
            try:
                idle = await _get_hid_idle_seconds()

                if idle >= PAUSE_THRESHOLD:
                    import time
                    if time.time() - self._last_fired < COOLDOWN:
                        await asyncio.sleep(10)
                        continue

                    app = await _get_frontmost_app()
                    if any(ca in app for ca in CODE_APPS):
                        clip = await _get_clipboard()
                        if len(clip) >= CLIP_MIN_CHARS:
                            import time as t
                            self._last_fired = t.time()
                            log.info("ThinkPause triggered — idle=%.0fs, app=%s", idle, app)
                            answer = await _ask_claude(clip[:CLIP_MAX_CHARS])
                            if answer and "Nothing useful" not in answer:
                                await _deliver(answer)
            except Exception as e:
                log.debug("ThinkPause error: %s", e)
            await asyncio.sleep(15)   # check every 15s

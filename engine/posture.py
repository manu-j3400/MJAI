"""
PostureMonitor — tracks continuous DEEP/FLOW mode time and queues break reminders.

After 90 minutes of unbroken focus time, injects a break notification into the
menubar queue so the user gets a human-friendly nudge — not a dumb Pomodoro alarm.
"""
import asyncio
import logging
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

STATE_PATH      = Path.home() / ".mjai" / ".state.json"
PENDING_OVERLAY = Path.home() / ".mjai" / ".pending_overlay"
BREAK_AFTER  = 90 * 60   # 90 minutes in seconds
REARM_AFTER  = 25 * 60   # don't re-fire for 25 min after a break
FOCUS_MODES  = {"DEEP", "FLOW"}

BREAK_MESSAGES = [
    "90 minutes in. Stand up, roll your shoulders, drink some water. You've earned it.",
    "Hour and a half gone. Quick break — even 3 minutes helps cognition.",
    "Your eyes need a rest too. Look at something 20 feet away for 20 seconds.",
    "Posture check. Unclench your jaw. Roll your neck. Back to it.",
    "Body reminder: you exist below the neck. Stand, stretch, move.",
]

_break_index = 0


def _get_break_message() -> str:
    global _break_index
    msg = BREAK_MESSAGES[_break_index % len(BREAK_MESSAGES)]
    _break_index += 1
    return msg


class PostureMonitor:
    """
    Runs as an async background task.
    Fires a break reminder when DEEP/FLOW mode has been active for BREAK_AFTER seconds.
    """

    def __init__(self, notify_callback=None):
        """
        notify_callback: async fn(message: str) that delivers the break nudge.
        If None, uses osascript notification directly.
        """
        self._notify = notify_callback
        self._last_break_time: float = 0
        self._mode_start_cache: Optional[float] = None

    def _read_mode_start(self) -> Optional[tuple[str, float]]:
        """Returns (mode_name, start_timestamp) from state file."""
        import json
        try:
            data = json.loads(STATE_PATH.read_text())
            mode = data.get("current_mode", "")
            if mode not in FOCUS_MODES:
                return None
            from datetime import datetime, timezone
            start_str = data.get("mode_start", "")
            dt = datetime.fromisoformat(start_str)
            return mode, dt.timestamp()
        except Exception:
            return None

    async def _fire_break(self):
        message = _get_break_message()
        log.info("PostureMonitor: break reminder — %s", message[:50])
        if self._notify:
            try:
                await self._notify(message)
            except Exception as e:
                log.debug("notify callback failed: %s", e)
        else:
            # Show on the overlay pill — no voice, no surprise audio
            try:
                PENDING_OVERLAY.write_text(f"yellow|{message}")
            except Exception:
                pass

    async def run(self):
        log.info("Posture monitor started (break after %dm)", BREAK_AFTER // 60)
        while True:
            try:
                info = self._read_mode_start()
                if info:
                    mode, start_ts = info
                    elapsed = time.time() - start_ts
                    since_break = time.time() - self._last_break_time

                    if elapsed >= BREAK_AFTER and since_break >= REARM_AFTER:
                        self._last_break_time = time.time()
                        await self._fire_break()
            except Exception as e:
                log.debug("Posture monitor error: %s", e)
            await asyncio.sleep(60)   # check every minute

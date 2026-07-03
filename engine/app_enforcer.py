"""
UnamOS App Enforcer
When a focus mode is active, automatically hides or quits apps that shouldn't
be running. If the user opens Twitter while in DEEP mode, it gets hidden
within 3 seconds — making distraction harder than focus.

Also handles window layout presets: positions and sizes app windows to match
the current mode's layout configuration.
"""
import asyncio
import logging
import subprocess
from typing import Optional

log = logging.getLogger(__name__)

# How often to check for blocked apps (seconds)
ENFORCE_INTERVAL = 3


def _get_visible_apps() -> list[str]:
    """Return names of all currently visible (not hidden) apps."""
    script = """\
tell application "System Events"
    set visibleApps to {}
    repeat with p in (processes where background only is false and visible is true)
        set end of visibleApps to name of p
    end repeat
    return visibleApps
end tell
"""
    try:
        r = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=5,
        )
        raw = r.stdout.strip()
        if not raw:
            return []
        return [a.strip() for a in raw.split(",")]
    except Exception:
        return []


def _hide_app(app_name: str):
    """Hide (not quit) an app so it's out of sight but recoverable."""
    script = f"""\
tell application "System Events"
    repeat with p in (processes where name contains "{app_name}")
        try
            set visible of p to false
        end try
    end repeat
end tell
"""
    subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5)
    log.info("Hid distraction: %s", app_name)


def _layout_window(app_name: str, x: int, y: int, w: int, h: int):
    """Position and resize a window for an app via AppleScript."""
    script = f"""\
tell application "System Events"
    repeat with p in (processes where name contains "{app_name}")
        try
            set position of first window of p to {{{x}, {y}}}
            set size of first window of p to {{{w}, {h}}}
        end try
    end repeat
end tell
"""
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5)
        log.info("Layout applied: %s → (%d,%d) %dx%d", app_name, x, y, w, h)
    except Exception as e:
        log.debug("Layout failed for %s: %s", app_name, e)


class AppEnforcer:
    """
    Runs as an async background task.
    Checks every ENFORCE_INTERVAL seconds whether blocked apps are visible
    and hides them if they are.
    Also applies window layout presets when called.
    """

    def __init__(self):
        self._block_apps: list[str] = []
        self._active = False
        self._notify_cb = None   # fn(app_name) → show overlay warning

    def set_mode(self, block_apps: list[str], window_layout: list[dict]):
        """Call this whenever the mode changes."""
        self._block_apps = [a.lower() for a in block_apps]
        self._active = bool(block_apps)
        # Apply layout immediately (non-blocking)
        if window_layout:
            asyncio.get_event_loop().run_in_executor(
                None, self._apply_layout, window_layout
            )

    def set_notify_callback(self, cb):
        self._notify_cb = cb

    def _apply_layout(self, layout: list[dict]):
        """Arrange windows according to the mode's layout preset."""
        for entry in layout:
            app  = entry.get("app", "")
            x    = int(entry.get("x", 0))
            y    = int(entry.get("y", 0))
            w    = int(entry.get("w", 800))
            h    = int(entry.get("h", 600))
            if app:
                _layout_window(app, x, y, w, h)

    async def run(self):
        """Background loop — checks for blocked apps."""
        log.info("App enforcer started")
        while True:
            if self._active and self._block_apps:
                await self._enforce()
            await asyncio.sleep(ENFORCE_INTERVAL)

    async def _enforce(self):
        loop = asyncio.get_event_loop()
        visible = await loop.run_in_executor(None, _get_visible_apps)
        for app in visible:
            for blocked in self._block_apps:
                if blocked in app.lower():
                    await loop.run_in_executor(None, _hide_app, app)
                    if self._notify_cb:
                        self._notify_cb(app)
                    break

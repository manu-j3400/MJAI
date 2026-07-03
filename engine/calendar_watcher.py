"""
UnamOS Calendar Watcher
Polls macOS Calendar.app every 60s via AppleScript.
Fires actions before and at meeting start:
  - 5 min before: overlay warning + optional COMMS mode switch
  - At start: overlay with meeting title + auto-open join URL if found
  - After meeting ends: restore previous mode
"""
import asyncio
import logging
import subprocess
import re
from datetime import datetime, timezone
from typing import Optional

log = logging.getLogger(__name__)

# How often to poll Calendar (seconds)
POLL_INTERVAL = 60

# Warn this many seconds before a meeting starts
WARN_BEFORE = 5 * 60   # 5 minutes
JOIN_BEFORE = 30        # 30 seconds — auto-open link just before start

# Regex patterns to find meeting join URLs in event notes/location
_JOIN_URL_RE = re.compile(
    r"https?://(?:"
    r"[a-zA-Z0-9\-]+\.zoom\.us/[^\s\"<>]+"
    r"|meet\.google\.com/[^\s\"<>]+"
    r"|teams\.microsoft\.com/[^\s\"<>]+"
    r"|[a-zA-Z0-9\-]+\.webex\.com/[^\s\"<>]+"
    r"|whereby\.com/[^\s\"<>]+"
    r"|us\d+web\.zoom\.us/[^\s\"<>]+"
    r")"
)

_FETCH_EVENTS_SCRIPT = """\
set results to {}
set nowDate to current date
set cutoff to nowDate + (40 * minutes)
tell application "Calendar"
    repeat with cal in calendars
        try
            set evs to (events of cal whose start date >= nowDate and start date <= cutoff)
            repeat with ev in evs
                set evTitle to summary of ev
                set evStart to (start date of ev) as string
                set evEnd to (end date of ev) as string
                set evNotes to ""
                try
                    set evNotes to description of ev
                end try
                set evLoc to ""
                try
                    set evLoc to location of ev
                end try
                set end of results to (evTitle & "|||" & evStart & "|||" & evEnd & "|||" & evNotes & "|||" & evLoc)
            end repeat
        end try
    end repeat
end tell
return results
"""


def _fetch_events() -> list[dict]:
    """Run AppleScript to get events starting in the next 40 minutes."""
    try:
        r = subprocess.run(
            ["osascript", "-e", _FETCH_EVENTS_SCRIPT],
            capture_output=True, text=True, timeout=10,
        )
        raw = r.stdout.strip()
        if not raw:
            return []
        events = []
        for line in raw.split(", "):
            line = line.strip()
            if "|||" not in line:
                continue
            parts = line.split("|||")
            if len(parts) < 5:
                continue
            title, start_str, end_str, notes, location = parts[0], parts[1], parts[2], parts[3], parts[4]
            try:
                # AppleScript date string: "Monday, June 30, 2026 at 3:00:00 PM"
                start_dt = _parse_as_date(start_str.strip())
                end_dt   = _parse_as_date(end_str.strip())
            except Exception:
                continue
            join_url = _find_join_url(notes + " " + location)
            events.append({
                "title":    title.strip(),
                "start":    start_dt,
                "end":      end_dt,
                "join_url": join_url,
            })
        return events
    except subprocess.TimeoutExpired:
        log.debug("Calendar fetch timed out")
        return []
    except Exception as e:
        log.debug("Calendar fetch error: %s", e)
        return []


def _parse_as_date(s: str) -> datetime:
    """Parse an AppleScript date string into a tz-aware datetime."""
    # Remove "at" from "Monday, June 30, 2026 at 3:00:00 PM"
    s = s.replace(" at ", " ")
    # Formats AppleScript may return (locale-dependent)
    for fmt in (
        "%A, %B %d, %Y %I:%M:%S %p",
        "%A, %B  %d, %Y %I:%M:%S %p",   # double-space for single-digit day
        "%A, %d %B %Y %I:%M:%S %p",
        "%d/%m/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M:%S",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"Cannot parse date: {s!r}")


def _find_join_url(text: str) -> Optional[str]:
    m = _JOIN_URL_RE.search(text)
    return m.group(0) if m else None


def _open_url(url: str):
    subprocess.Popen(["open", url])


def _notify(title: str, msg: str):
    subprocess.run(
        ["osascript", "-e",
         f'display notification "{msg}" with title "{title}"'],
        check=False,
    )


class CalendarWatcher:
    """
    Async task: polls Calendar.app and fires callbacks.
    Integrate by calling `start()` inside the engine event loop.
    """

    def __init__(self, on_meeting_soon=None, on_meeting_start=None, on_meeting_end=None):
        """
        on_meeting_soon(event): called 5 minutes before start
        on_meeting_start(event): called at meeting start (±30s)
        on_meeting_end(event): called when meeting ends
        """
        self._on_soon  = on_meeting_soon
        self._on_start = on_meeting_start
        self._on_end   = on_meeting_end
        self._warned: set[str] = set()    # event keys already shown 5-min warn
        self._started: set[str] = set()   # event keys already auto-joined
        self._ended: set[str] = set()     # event keys end-fired

    def _key(self, ev: dict) -> str:
        return f"{ev['title']}|{ev['start'].isoformat()}"

    async def run(self):
        log.info("Calendar watcher started (polling every %ds)", POLL_INTERVAL)
        while True:
            try:
                await self._tick()
            except Exception as e:
                log.warning("Calendar watcher error: %s", e)
            await asyncio.sleep(POLL_INTERVAL)

    async def _tick(self):
        loop = asyncio.get_event_loop()
        events = await loop.run_in_executor(None, _fetch_events)
        now = datetime.now(timezone.utc)

        for ev in events:
            key = self._key(ev)
            secs_until = (ev["start"] - now).total_seconds()
            secs_since_end = (now - ev["end"]).total_seconds()

            # 5-minute warning (fire once)
            if 0 < secs_until <= WARN_BEFORE and key not in self._warned:
                self._warned.add(key)
                log.info("Meeting soon: %s in %.0fs", ev["title"], secs_until)
                if self._on_soon:
                    self._on_soon(ev)

            # At meeting start — auto-open join link (fire once, within 90s window)
            if -90 <= secs_until <= JOIN_BEFORE and key not in self._started:
                self._started.add(key)
                log.info("Meeting starting: %s", ev["title"])
                if ev.get("join_url"):
                    log.info("Auto-opening join URL: %s", ev["join_url"])
                    _open_url(ev["join_url"])
                if self._on_start:
                    self._on_start(ev)

        # Check for meetings that just ended (not in current fetch → ended)
        active_keys = {self._key(ev) for ev in events}
        for key in list(self._started):
            if key not in active_keys and key not in self._ended:
                self._ended.add(key)
                log.info("Meeting ended: %s", key.split("|")[0])
                if self._on_end:
                    self._on_end({"title": key.split("|")[0]})

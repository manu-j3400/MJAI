"""
ActivityTracker — learns the user's day.

Samples the frontmost app every SAMPLE seconds (skipping idle time), logs an
event whenever focus context changes: app, window title, browser URL, and any
search query extracted from it, plus the active UnamOS mode.

Storage: ~/.mjai/activity/YYYY-MM-DD.jsonl — local only, one compact JSON
object per line. summarize_day() turns a day's log into stats for workflows
(time per app, top searches, hourly rhythm, per-mode split).
"""
import asyncio
import json
import logging
import re
import time
from datetime import datetime, date
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, parse_qs

log = logging.getLogger(__name__)

ACTIVITY_DIR = Path.home() / ".mjai" / "activity"
STATE_PATH   = Path.home() / ".mjai" / ".state.json"
SAMPLE       = 15          # seconds between samples
IDLE_SKIP    = 180         # skip logging when idle longer than this

BROWSERS = {"arc", "google chrome", "safari", "comet"}

SEARCH_PARAMS = {
    "www.google.com":      "q",
    "google.com":          "q",
    "duckduckgo.com":      "q",
    "www.bing.com":        "q",
    "www.youtube.com":     "search_query",
    "www.perplexity.ai":   "q",
    "github.com":          "q",
}


async def _osascript(script: str, timeout: float = 3) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript", "-e", script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return stdout.decode().strip()
    except Exception:
        return ""


async def _hid_idle_seconds() -> float:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ioreg", "-c", "IOHIDSystem",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=4)
        m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', stdout.decode())
        if m:
            return int(m.group(1)) / 1_000_000_000
    except Exception:
        pass
    return 0


def _extract_search(url: str) -> Optional[str]:
    try:
        p = urlparse(url)
        param = SEARCH_PARAMS.get(p.netloc.lower())
        if param:
            q = parse_qs(p.query).get(param)
            if q and q[0].strip():
                return q[0].strip()[:120]
    except Exception:
        pass
    return None


def _current_mode() -> str:
    try:
        return json.loads(STATE_PATH.read_text()).get("current_mode", "")
    except Exception:
        return ""


IGNORE_PATH = Path.home() / ".mjai" / ".activity_ignore"


def _ignored_domains() -> set:
    """Domains the user never wants logged (one per line, e.g. banking).
    URLs/searches on these domains are dropped; the app itself still logs."""
    try:
        return {l.strip().lower() for l in IGNORE_PATH.read_text().splitlines()
                if l.strip() and not l.startswith("#")}
    except Exception:
        return set()


class ActivityTracker:
    def __init__(self):
        self._last_key = None        # (app, domain) — dedupe consecutive samples
        ACTIVITY_DIR.mkdir(parents=True, exist_ok=True)

    async def _frontmost(self) -> str:
        return (await _osascript(
            'tell application "System Events" to get name of first application process whose frontmost is true'
        )).strip()

    async def _window_title(self) -> str:
        return (await _osascript(
            'tell application "System Events" to get title of front window of (first application process whose frontmost is true)'
        )).strip()[:150]

    async def _browser_url(self, app: str) -> str:
        name = {"arc": "Arc", "google chrome": "Google Chrome",
                "safari": "Safari", "comet": "Comet"}.get(app.lower())
        if not name:
            return ""
        if name == "Safari":
            script = f'tell application "{name}" to get URL of current tab of front window'
        else:
            script = f'tell application "{name}" to get URL of active tab of front window'
        return (await _osascript(script)).strip()[:300]

    def _write(self, event: dict):
        path = ACTIVITY_DIR / f"{date.today().isoformat()}.jsonl"
        try:
            with open(path, "a") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception as e:
            log.debug("activity write failed: %s", e)

    async def run(self):
        log.info("Activity tracker started (sample every %ds, local-only log)", SAMPLE)
        while True:
            try:
                idle = await _hid_idle_seconds()
                if idle < IDLE_SKIP:
                    app = await self._frontmost()
                    if app:
                        url = ""
                        search = None
                        if app.lower() in BROWSERS:
                            url = await self._browser_url(app)
                            search = _extract_search(url) if url else None
                        domain = urlparse(url).netloc if url else ""
                        if domain and domain.lower() in _ignored_domains():
                            url, search = "", None   # keep the app, drop the where
                        key = (app, domain)
                        if key != self._last_key or search:
                            self._last_key = key
                            title = await self._window_title()
                            self._write({
                                "ts": datetime.now().isoformat(timespec="seconds"),
                                "app": app,
                                "title": title,
                                "url": url,
                                "search": search,
                                "mode": _current_mode(),
                            })
            except Exception as e:
                log.debug("activity tracker error: %s", e)
            await asyncio.sleep(SAMPLE)


def summarize_day_data(day: Optional[str] = None) -> dict:
    """Structured stats for a day's activity — dict form, used by the API
    and by summarize_day() below.

    Returns: {day, events, apps: [{app, seconds}], modes: [{mode, seconds}],
              sites: [{domain, count}], searches: [str], hourly: [int]*24}
    """
    day = day or date.today().isoformat()
    empty = {"day": day, "events": 0, "apps": [], "modes": [],
             "sites": [], "searches": [], "hourly": [0] * 24}
    path = ACTIVITY_DIR / f"{day}.jsonl"
    if not path.exists():
        return empty

    events = []
    for line in path.read_text().splitlines():
        try:
            events.append(json.loads(line))
        except Exception:
            continue
    if not events:
        return empty

    # Approximate time per app: each event owns the gap to the next event,
    # capped so long absences don't inflate a single app.
    app_secs: dict = {}
    mode_secs: dict = {}
    hourly = [0] * 24
    searches = []
    domains: dict = {}
    for i, ev in enumerate(events):
        try:
            t0 = datetime.fromisoformat(ev["ts"])
        except Exception:
            continue
        try:
            t1 = datetime.fromisoformat(events[i + 1]["ts"]) if i + 1 < len(events) else t0
        except Exception:
            t1 = t0
        span = min((t1 - t0).total_seconds(), 600)
        app_secs[ev["app"]] = app_secs.get(ev["app"], 0) + span
        if ev.get("mode"):
            mode_secs[ev["mode"]] = mode_secs.get(ev["mode"], 0) + span
        hourly[t0.hour] += 1
        if ev.get("search"):
            searches.append(ev["search"])
        if ev.get("url"):
            d = urlparse(ev["url"]).netloc
            if d:
                domains[d] = domains.get(d, 0) + 1

    return {
        "day": day,
        "events": len(events),
        "apps": [{"app": a, "seconds": int(s)}
                 for a, s in sorted(app_secs.items(), key=lambda kv: -kv[1])],
        "modes": [{"mode": m, "seconds": int(s)}
                  for m, s in sorted(mode_secs.items(), key=lambda kv: -kv[1])],
        "sites": [{"domain": d, "count": n}
                  for d, n in sorted(domains.items(), key=lambda kv: -kv[1])],
        "searches": searches,
        "hourly": hourly,
    }


def summarize_day(day: Optional[str] = None) -> str:
    """Compact plain-text stats for a day's activity — built for Claude prompts."""
    data = summarize_day_data(day)
    day = data["day"]
    if not data["events"]:
        return f"No activity recorded for {day}."

    def fmt_secs(s):
        h, m = int(s // 3600), int(s % 3600 // 60)
        return f"{h}h{m:02d}m" if h else f"{m}m"

    top_apps = data["apps"][:10]
    top_domains = data["sites"][:8]
    searches = data["searches"]
    busy_hours = sorted(
        ((h, n) for h, n in enumerate(data["hourly"]) if n),
        key=lambda kv: -kv[1])[:5]

    out = [f"Activity for {day} — {data['events']} context switches"]
    out.append("Time per app: " + ", ".join(
        f"{a['app']} {fmt_secs(a['seconds'])}" for a in top_apps))
    if data["modes"]:
        out.append("Time per mode: " + ", ".join(
            f"{m['mode']} {fmt_secs(m['seconds'])}" for m in data["modes"]))
    if top_domains:
        out.append("Top sites: " + ", ".join(
            f"{s['domain']} ({s['count']}x)" for s in top_domains))
    if searches:
        out.append(f"Searches ({len(searches)}): " + " | ".join(searches[-25:]))
    out.append("Most active hours: " + ", ".join(f"{h}:00 ({n})" for h, n in busy_hours))
    return "\n".join(out)

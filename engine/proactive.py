"""
ProactiveNudger — the payoff of activity tracking.

Every CHECK_INTERVAL it looks at the last hour of live behavior (from
~/.mjai/activity/YYYY-MM-DD.jsonl) plus the learned habits in memory
("user_patterns") and asks Claude whether there is ONE clearly useful,
non-obvious nudge — a pattern being repeated, a time sink underway, or a
mode mismatch (coding in REST, YouTube in DEEP). Almost always the answer
is SKIP; when it isn't, the nudge lands on the overlay pill.

Deliberately rare: hard gates (idle, quiet hours, 90-min cooldown persisted
across restarts, minimum activity volume) run before any Claude call.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

CHECK_INTERVAL   = 20 * 60      # seconds between checks
NUDGE_COOLDOWN   = 90 * 60      # min seconds between nudges (persisted)
IDLE_LIMIT       = 5 * 60       # skip when HID idle longer than this
QUIET_START      = 23           # 23:00 …
QUIET_END        = 8            # … 08:00 = no nudges
MIN_EVENTS       = 8            # min activity events in the last hour
MAX_NUDGE_WORDS  = 30           # longer replies are treated as rambling → skip

MJAI_DIR         = Path.home() / ".mjai"
ACTIVITY_DIR     = MJAI_DIR / "activity"
STATE_PATH       = MJAI_DIR / ".state.json"
LAST_NUDGE_PATH  = MJAI_DIR / ".last_nudge"
OVERLAY_PATH     = MJAI_DIR / ".pending_overlay"

FOCUS_MODES   = {"DEEP", "FLOW"}
OFF_MODES     = {"REST"}
NEUTRAL_MODES = {"BOOT", "COMMS"}


# ── low-level helpers ─────────────────────────────────────────────────────────

async def _get_hid_idle_seconds() -> float:
    """Seconds since last HID (keyboard/mouse) event — same pattern as think_pause."""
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


def _read_last_nudge_ts() -> float:
    """Unix ts of the last nudge, persisted so restarts don't reset the cooldown."""
    try:
        return float(LAST_NUDGE_PATH.read_text().strip())
    except Exception:
        return 0.0


def _write_last_nudge_ts(ts: float) -> None:
    try:
        LAST_NUDGE_PATH.write_text(str(ts))
    except Exception as e:
        log.debug("ProactiveNudger: last_nudge write failed: %s", e)


def _current_mode_state() -> tuple[str, int]:
    """Returns (mode, minutes_in_mode) from ~/.mjai/.state.json."""
    try:
        state = json.loads(STATE_PATH.read_text())
        mode = state.get("current_mode", "") or ""
        minutes = 0
        start = state.get("mode_start")
        if start:
            t0 = datetime.fromisoformat(start)
            now = datetime.now(timezone.utc) if t0.tzinfo else datetime.now()
            minutes = max(int((now - t0).total_seconds() // 60), 0)
        return mode, minutes
    except Exception:
        return "", 0


def _events_last_hour(now: Optional[datetime] = None) -> list:
    """Read today's activity JSONL directly; keep events with ts in the last hour."""
    now = now or datetime.now()
    cutoff = now - timedelta(hours=1)
    path = ACTIVITY_DIR / f"{now.date().isoformat()}.jsonl"
    events = []
    try:
        for line in path.read_text().splitlines():
            try:
                ev = json.loads(line)
                ts = datetime.fromisoformat(ev["ts"])
                if cutoff <= ts <= now:
                    events.append(ev)
            except Exception:
                continue
    except Exception:
        pass
    return events


# ── gates ─────────────────────────────────────────────────────────────────────

def _is_quiet_hours(now: datetime) -> bool:
    return now.hour >= QUIET_START or now.hour < QUIET_END


def _gate(now: datetime, idle_seconds: float, last_nudge_ts: float,
          recent_event_count: int) -> tuple[bool, str]:
    """Pure skip logic — returns (ok, reason). Testable with fake inputs."""
    if idle_seconds > IDLE_LIMIT:
        return False, f"idle {idle_seconds:.0f}s > {IDLE_LIMIT}s"
    if _is_quiet_hours(now):
        return False, f"quiet hours ({now.hour:02d}:00)"
    since = now.timestamp() - last_nudge_ts
    if since < NUDGE_COOLDOWN:
        return False, f"cooldown ({since / 60:.0f}m since last nudge < {NUDGE_COOLDOWN // 60}m)"
    if recent_event_count < MIN_EVENTS:
        return False, f"only {recent_event_count} events in last hour (< {MIN_EVENTS})"
    return True, ""


# ── prompt ────────────────────────────────────────────────────────────────────

def _format_patterns(val) -> str:
    """user_patterns may be a list of habit lines or a single string."""
    if not val:
        return "(none learned yet)"
    if isinstance(val, list):
        lines = [str(v).strip() for v in val if str(v).strip()]
        return "\n".join(f"- {l}" for l in lines[-15:]) or "(none learned yet)"
    return str(val).strip()[:1200] or "(none learned yet)"


def _summarize_events(events: list, now: datetime) -> str:
    """Compact 'last hour' digest: app minutes, top domains, searches."""
    from urllib.parse import urlparse
    app_secs: dict = {}
    domains: dict = {}
    searches: list = []
    for i, ev in enumerate(events):
        try:
            t0 = datetime.fromisoformat(ev["ts"])
        except Exception:
            continue
        try:
            t1 = datetime.fromisoformat(events[i + 1]["ts"]) if i + 1 < len(events) else now
        except Exception:
            t1 = t0
        span = min(max((t1 - t0).total_seconds(), 0), 600)
        app_secs[ev.get("app", "?")] = app_secs.get(ev.get("app", "?"), 0) + span
        if ev.get("url"):
            d = urlparse(ev["url"]).netloc
            if d:
                domains[d] = domains.get(d, 0) + 1
        if ev.get("search"):
            searches.append(ev["search"])

    apps = ", ".join(f"{a} {int(s // 60)}m"
                     for a, s in sorted(app_secs.items(), key=lambda kv: -kv[1])[:8])
    out = [f"Apps (last hour): {apps or 'none'}"]
    if domains:
        out.append("Top domains: " + ", ".join(
            f"{d} ({n}x)" for d, n in sorted(domains.items(), key=lambda kv: -kv[1])[:6]))
    if searches:
        out.append("Searches: " + " | ".join(searches[-8:]))
    return "\n".join(out)


def _build_prompt(now: datetime, mode: str, mode_minutes: int,
                  events: list, patterns) -> str:
    return f"""You watch a developer's machine and send at most one short nudge every couple of hours.

Now: {now.strftime('%A %H:%M')}. UnamOS mode: {mode or 'none'} ({mode_minutes} min in this mode).
Mode meanings: DEEP/FLOW = focus, REST = off, BOOT/COMMS = neutral.

{_summarize_events(events, now)}

Learned user patterns:
{_format_patterns(patterns)}

If — and only if — there is ONE clearly useful, non-obvious nudge (a pattern being repeated, a time sink underway, or a mode mismatch like coding in REST or YouTube in DEEP), output it in 18 words or fewer, actionable and specific. Direct and peer-like, never preachy. No preamble, no quotes.
Otherwise output exactly SKIP."""


# ── Claude call + parsing ─────────────────────────────────────────────────────

async def _ask_claude(prompt: str) -> str:
    claude_bin = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    try:
        env = dict(os.environ)
        env["CLAUDE_DISABLE_DESKTOP"] = "1"
        env.pop("CLAUDECODE", None)   # allow spawning even under a dev CC session
        proc = await asyncio.create_subprocess_exec(
            claude_bin, "-p", prompt,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd="/tmp",
            env=env,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        return stdout.decode().strip()
    except Exception as e:
        log.debug("ProactiveNudger: Claude call failed: %s", e)
        return ""


def _parse_nudge(response: str) -> str:
    """Returns the nudge text, or '' when the response is SKIP-ish/empty/rambling."""
    text = (response or "").strip().strip('"').strip()
    if not text:
        return ""
    first = text.splitlines()[0].strip()
    if first.upper().rstrip(".!").strip() == "SKIP" or first.upper().startswith("SKIP"):
        return ""
    if len(first.split()) > MAX_NUDGE_WORDS:
        return ""
    return first[:160]


def _deliver(message: str) -> None:
    """Append one plain-text line to the overlay queue — no audio, ever."""
    with open(OVERLAY_PATH, "a") as f:
        f.write(message[:160].replace("\n", " ") + "\n")


# ── nudger ────────────────────────────────────────────────────────────────────

class ProactiveNudger:
    """Async background service: rare, well-timed nudges from learned patterns
    + live behavior. Every failure path is contained — the loop never dies."""

    async def _get_patterns(self):
        try:
            from engine.memory import get_store
            return await get_store().get("user_patterns")
        except Exception as e:
            log.debug("ProactiveNudger: memory read failed: %s", e)
            return None

    async def _nudge_flow(self, events: list, now: datetime) -> str:
        """Build prompt → ask Claude → parse → deliver. Returns the nudge sent ('' if none)."""
        mode, mode_minutes = _current_mode_state()
        patterns = await self._get_patterns()
        prompt = _build_prompt(now, mode, mode_minutes, events, patterns)
        response = await _ask_claude(prompt)
        nudge = _parse_nudge(response)
        if not nudge:
            log.debug("ProactiveNudger: Claude said SKIP (raw=%r)", (response or "")[:80])
            return ""
        try:
            _deliver(nudge)
        except Exception as e:
            log.debug("ProactiveNudger: overlay write failed: %s", e)
            return ""
        _write_last_nudge_ts(time.time())
        log.info("ProactiveNudger: nudge sent — %s", nudge)
        return nudge

    async def check_once(self) -> str:
        """One full gated check. Returns what happened (for logs/tests)."""
        now = datetime.now()
        idle = await _get_hid_idle_seconds()
        events = _events_last_hour(now)
        ok, reason = _gate(now, idle, _read_last_nudge_ts(), len(events))
        if not ok:
            log.debug("ProactiveNudger: skipped — %s", reason)
            return f"skipped: {reason}"
        nudge = await self._nudge_flow(events, now)
        return f"nudged: {nudge}" if nudge else "checked: no nudge"

    async def run(self):
        log.info("ProactiveNudger started (every %dm, cooldown %dm, quiet %02d:00-%02d:00)",
                 CHECK_INTERVAL // 60, NUDGE_COOLDOWN // 60, QUIET_START, QUIET_END)
        while True:
            try:
                await self.check_once()
            except Exception as e:
                log.debug("ProactiveNudger error: %s", e)
            await asyncio.sleep(CHECK_INTERVAL)

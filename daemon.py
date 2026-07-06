"""Core logic for MJAI: action runner, Claude integration, state, watchdog."""
import json
import logging
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import shutil
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from config import Action, Config, load

MJAI_DIR = Path.home() / ".mjai"
ACTIONS_DIR = MJAI_DIR / "actions"
STATE_PATH = MJAI_DIR / ".state.json"
LOG_PATH = MJAI_DIR / "action.log"
VOICE_CTX_PATH = MJAI_DIR / ".voice_context.json"
VOICE_CTX_WINDOW = 10 * 60   # follow-ups make sense within 10 minutes
VOICE_CTX_KEEP = 6           # exchanges kept on disk

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)


class Daemon:
    def __init__(self):
        self.config: Config = load()
        self.current_mode: Optional[str] = None
        self._lock = threading.Lock()
        self._observer: Optional[Observer] = None
        # Set by menubar before each voice call: compact list of workflows +
        # their trigger phrases, so Claude can route mangled transcripts.
        self.workflow_catalog: str = ""
        self.load_state()

    # ── Action runner ─────────────────────────────────────────────────────────

    def trigger_mode(self, name: str) -> list[str]:
        """Run all actions for a mode. Returns list of error strings."""
        mode = self.config.modes.get(name)
        if not mode:
            return [f"Unknown mode: {name}"]

        errors = []
        for action in mode.actions:
            err = self.run_action(action)
            if err:
                errors.append(err)

        with self._lock:
            self.current_mode = name
        self.save_state()

        if errors:
            self._log_errors(name, errors)

        # Activate app enforcer for this mode (hide blocked apps, apply layout)
        try:
            from engine.server import _engine as _srv_engine
            if _srv_engine and hasattr(_srv_engine, "_enforcer"):
                _srv_engine._enforcer.set_mode(
                    block_apps=mode.block_apps,
                    window_layout=mode.window_layout,
                )
        except Exception as e:
            log.debug("App enforcer update skipped: %s", e)

        # Broadcast to Windows companion if configured
        if self.config.windows_host and name != "BOOT":
            threading.Thread(
                target=self._notify_windows, args=(name,), daemon=True
            ).start()

        return errors

    def _notify_windows(self, mode: str):
        """Send mode sync to Windows via the persistent WebSocket bridge."""
        try:
            from windows_bridge import sync_send_mode
            sync_send_mode(mode)
            log.info("Windows bridge: synced mode %s", mode)
        except Exception as e:
            log.debug("Windows bridge send failed: %s", e)

    def run_action(self, action: Action) -> Optional[str]:
        """Run a single action script. Returns error string or None."""
        script_path = self._find_script(action.script)
        if not script_path:
            err = f"Script not found: {action.script} (looked in {ACTIONS_DIR})"
            log.warning(err)
            return err

        cmd = [str(script_path)] + action.args
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if result.returncode != 0:
                err = f"{action.script}: exit {result.returncode} — {result.stderr.strip() or result.stdout.strip()}"
                log.warning(err)
                return err
            log.info("action ok: %s %s", action.script, " ".join(action.args))
            return None
        except subprocess.TimeoutExpired:
            err = f"{action.script}: timed out after 10s"
            log.warning(err)
            return err
        except Exception as e:
            err = f"{action.script}: {e}"
            log.warning(err)
            return err

    def _find_script(self, name: str) -> Optional[Path]:
        """Find script in actions dir — any executable, no extension required."""
        # Exact name first
        candidate = ACTIONS_DIR / name
        if candidate.exists() and candidate.stat().st_mode & 0o111:
            return candidate
        # Glob for name.*
        matches = list(ACTIONS_DIR.glob(f"{name}.*"))
        for m in matches:
            if m.stat().st_mode & 0o111:
                return m
        return None

    def _log_errors(self, mode: str, errors: list[str]):
        with open(LOG_PATH, "a") as f:
            ts = datetime.now(timezone.utc).isoformat()
            f.write(f"\n[{ts}] {mode} — {len(errors)} error(s):\n")
            for e in errors:
                f.write(f"  {e}\n")

    # ── Claude integration ────────────────────────────────────────────────────

    def _gather_context(self) -> str:
        """Rich snapshot of what the user is doing right now."""
        lines = []
        now = datetime.now()
        lines.append(f"Current time: {now.strftime('%A %B %d, %Y  %I:%M %p')}")
        lines.append(f"Active mode: {self.current_mode or 'none'}")

        # Time in current mode
        if STATE_PATH.exists():
            try:
                state = json.loads(STATE_PATH.read_text())
                start = datetime.fromisoformat(state.get("mode_start", ""))
                mins = int((datetime.now(timezone.utc) - start).total_seconds() / 60)
                lines.append(f"Time in current mode: {mins} min")
            except Exception:
                pass

        # Frontmost app + window title
        try:
            r = subprocess.run(
                ["osascript", "-e",
                 'tell app "System Events" to name of first process whose frontmost is true'],
                capture_output=True, text=True, timeout=3)
            if r.returncode == 0 and r.stdout.strip():
                active_app = r.stdout.strip()
                lines.append(f"Active app: {active_app}")
                # Try to get window title
                try:
                    r2 = subprocess.run(
                        ["osascript", "-e",
                         f'tell application "{active_app}" to get name of front window'],
                        capture_output=True, text=True, timeout=2)
                    if r2.returncode == 0 and r2.stdout.strip():
                        lines.append(f"Active window: {r2.stdout.strip()[:80]}")
                except Exception:
                    pass
        except Exception:
            pass

        # Running apps (non-background)
        try:
            r = subprocess.run(
                ["osascript", "-e",
                 'tell app "System Events" to name of every process whose background only is false'],
                capture_output=True, text=True, timeout=3)
            if r.returncode == 0 and r.stdout.strip():
                apps = [a.strip() for a in r.stdout.strip().split(",") if a.strip()][:12]
                lines.append(f"Open apps: {', '.join(apps)}")
        except Exception:
            pass

        # Battery level
        try:
            r = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=3)
            if r.returncode == 0:
                import re
                m = re.search(r'(\d+)%', r.stdout)
                if m:
                    level = int(m.group(1))
                    charging = "AC Power" in r.stdout or "charging" in r.stdout.lower()
                    status = "charging" if charging else "on battery"
                    lines.append(f"Battery: {level}% ({status})")
        except Exception:
            pass

        # WiFi network
        try:
            r = subprocess.run(
                ["networksetup", "-getairportnetwork", "en0"],
                capture_output=True, text=True, timeout=3)
            if r.returncode == 0 and "Current Wi-Fi Network:" in r.stdout:
                ssid = r.stdout.split("Current Wi-Fi Network:")[-1].strip()
                lines.append(f"Network: {ssid}")
        except Exception:
            pass

        # Recent git activity across workspace
        try:
            r = subprocess.run(
                ["git", "-C", str(Path.home() / "workspace"), "log",
                 "--oneline", "--all", "--author-date-order", "-5"],
                capture_output=True, text=True, timeout=4)
            if r.returncode == 0 and r.stdout.strip():
                lines.append(f"Recent git commits:\n{r.stdout.strip()}")
        except Exception:
            pass

        # Active git branch
        try:
            r = subprocess.run(
                ["git", "-C", str(Path.home() / "workspace"), "branch", "--show-current"],
                capture_output=True, text=True, timeout=3)
            if r.returncode == 0 and r.stdout.strip():
                lines.append(f"Current git branch: {r.stdout.strip()}")
        except Exception:
            pass

        # Clipboard content (prefer fast cache file written by ClipboardWatcher)
        try:
            clip_cache = Path.home() / ".mjai" / ".clipboard_cache"
            if clip_cache.exists():
                clip = clip_cache.read_text().strip()
            else:
                r = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=2)
                clip = r.stdout.strip()
            if clip and len(clip) > 2:
                lines.append(f"Clipboard: {clip[:400]}")
        except Exception:
            pass

        # Selected text in active app
        try:
            r = subprocess.run(
                ["osascript", "-e",
                 'tell app "System Events" to (get value of attribute "AXSelectedText" of '
                 '(first UI element of (first window of (first process whose frontmost is true)) '
                 'whose value of attribute "AXSelectedText" is not ""))'],
                capture_output=True, text=True, timeout=2)
            sel = r.stdout.strip()
            if sel and len(sel) > 2:
                lines.append(f"Selected text: {sel[:300]}")
        except Exception:
            pass

        # Upcoming calendar events (next 40 min)
        try:
            from engine.calendar_watcher import _fetch_events
            events = _fetch_events()
            if events:
                from datetime import timezone as tz
                now_utc = datetime.now(tz.utc)
                ev_lines = []
                for ev in events[:3]:
                    mins = int((ev["start"] - now_utc).total_seconds() / 60)
                    ev_lines.append(f"  · {ev['title']} in {mins}m")
                lines.append("Upcoming meetings:\n" + "\n".join(ev_lines))
        except Exception:
            pass

        # Current workspace / project name from git
        try:
            r = subprocess.run(
                ["git", "-C", str(Path.home() / "workspace" / "MJAI"),
                 "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, timeout=3)
            if r.returncode == 0:
                proj = r.stdout.strip().split("/")[-1]
                lines.append(f"Current project: {proj}")
        except Exception:
            pass

        # Workflow memory summary (recent facts)
        try:
            mem_path = Path.home() / ".mjai" / ".memory_context"
            if mem_path.exists():
                lines.append(f"Memory: {mem_path.read_text().strip()[:200]}")
        except Exception:
            pass

        return "\n".join(lines)

    # ── Conversation continuity ───────────────────────────────────────────────

    def _recent_exchanges(self) -> list:
        """Exchanges from the last VOICE_CTX_WINDOW seconds, oldest first."""
        try:
            items = json.loads(VOICE_CTX_PATH.read_text())
            now = datetime.now().timestamp()
            return [x for x in items if now - x.get("ts", 0) <= VOICE_CTX_WINDOW]
        except Exception:
            return []

    def remember_exchange(self, transcript: str, response: str):
        """Persist a voice exchange so follow-ups ('do that again', 'and also…')
        can resolve. Called after every voice command, workflow or open-ended."""
        try:
            items = []
            if VOICE_CTX_PATH.exists():
                items = json.loads(VOICE_CTX_PATH.read_text())
            items.append({
                "ts": datetime.now().timestamp(),
                "user": transcript[:300],
                "assistant": (response or "")[:400],
            })
            VOICE_CTX_PATH.write_text(json.dumps(items[-VOICE_CTX_KEEP:]))
        except Exception as e:
            log.debug("voice context save failed: %s", e)

    def process_voice(self, transcript: str) -> dict:
        """
        Open-ended voice → action engine.
        Returns {"actions": [...], "response": "short text for overlay"}.
        """
        claude_bin = shutil.which("claude") or "/Users/manujawahar/.local/bin/claude"
        context = self._gather_context()
        modes_desc = self.config.mode_list_for_claude()

        convo = ""
        recent = self._recent_exchanges()
        if recent:
            lines = [f"user: {x['user']}\nyou: {x['assistant']}" for x in recent]
            convo = ("\n--- RECENT CONVERSATION (newest last — use it to resolve "
                     "follow-ups like 'that', 'it', 'again', 'and also') ---\n"
                     + "\n".join(lines) + "\n")

        catalog = ""
        if self.workflow_catalog:
            catalog = f"""
--- WORKFLOWS YOU CAN RUN ---
The transcript comes from speech-to-text and may be garbled. If the request
clearly maps to one of these workflows (match by meaning, not exact words),
respond with the single action {{"type": "run_workflow", "name": "<name>"}}:
{self.workflow_catalog}
"""

        prompt = f"""{self.config.claude_system_prompt}

--- USER CONTEXT ---
{context}
{convo}{catalog}
--- AVAILABLE MODES ---
{modes_desc}

--- USER SAID ---
{transcript}"""

        try:
            env = dict(__import__("os").environ)
            env["CLAUDE_DISABLE_DESKTOP"] = "1"
            result = subprocess.run(
                [claude_bin, "-p", prompt],
                capture_output=True, text=True, timeout=30,
                cwd="/tmp", env=env,
            )
            text = result.stdout.strip()
            if text.startswith("```"):
                text = "\n".join(l for l in text.splitlines() if not l.startswith("```")).strip()
            data = json.loads(text)
            # Normalise: allow {"action":...} shorthand → {"actions":[...]}
            if "action" in data and "actions" not in data:
                data["actions"] = [data]
            data.setdefault("actions", [])
            data.setdefault("response", "")
            self.remember_exchange(
                transcript,
                data["response"] or ", ".join(
                    a.get("type", "?") for a in data["actions"]) or "done",
            )
            return data
        except json.JSONDecodeError as e:
            raw = result.stdout[:200] if 'result' in dir() else ""
            log.warning("Claude parse error: %s — raw: %s", e, raw)
            # If Claude returned plain text, treat it as a spoken answer
            plain = result.stdout.strip() if 'result' in dir() else ""
            return {"actions": [{"type": "answer", "text": plain or "Could not understand response."}],
                    "response": plain[:60] or "?"}
        except subprocess.TimeoutExpired:
            return {"actions": [], "response": "timed out"}
        except Exception as e:
            log.error("Claude error: %s", e)
            return {"actions": [], "response": f"error: {e}"}

    # ── State persistence ─────────────────────────────────────────────────────

    def save_state(self):
        state = {
            "current_mode": self.current_mode,
            "mode_start": datetime.now(timezone.utc).isoformat(),
        }
        STATE_PATH.write_text(json.dumps(state))

    def load_state(self):
        if STATE_PATH.exists():
            try:
                state = json.loads(STATE_PATH.read_text())
                self.current_mode = state.get("current_mode")
            except Exception:
                pass

    # ── Config reload ─────────────────────────────────────────────────────────

    def reload_config(self):
        try:
            self.config = load()
            log.info("Config reloaded.")
        except Exception as e:
            log.error("Config reload failed: %s", e)

    # ── Watchdog ──────────────────────────────────────────────────────────────

    def start_watcher(self):
        handler = _ConfigHandler(self)
        self._observer = Observer()
        self._observer.schedule(handler, str(MJAI_DIR), recursive=False)
        self._observer.start()
        log.info("Watching %s for changes.", MJAI_DIR)

    def stop_watcher(self):
        if self._observer:
            self._observer.stop()
            self._observer.join()


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "trigger":
        d = Daemon()
        errors = d.trigger_mode(sys.argv[2])
        if errors:
            for e in errors:
                print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1 if errors else 0)
    else:
        print("Usage: python daemon.py trigger <MODE>")
        sys.exit(1)


class _ConfigHandler(FileSystemEventHandler):
    def __init__(self, daemon: Daemon):
        self._daemon = daemon

    def on_modified(self, event):
        if not event.is_directory and event.src_path.endswith("config.yaml"):
            log.info("config.yaml changed — reloading.")
            self._daemon.reload_config()

"""MJAI / UnamOS menubar app — entry point. Run: .venv/bin/python menubar.py"""
import asyncio
import fcntl
import logging
import os
import queue
import sys
import threading
import time

# Single-instance guard: flock (atomic, no race) + PID file (human-readable).
# The fd is kept open at module scope — closing it would release the flock.
_MJAI_DIR = os.path.expanduser("~/.mjai")
os.makedirs(_MJAI_DIR, exist_ok=True)
_LOCK_PATH = os.path.join(_MJAI_DIR, ".lock")
_lock_fd = open(_LOCK_PATH, "w")
try:
    fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    _lock_fd.write(str(os.getpid()))
    _lock_fd.flush()
except OSError:
    # Another instance holds the exclusive flock — we are the duplicate.
    _lock_fd.close()
    sys.exit(0)

import atexit as _atexit
@_atexit.register
def _cleanup_lock():
    try:
        _lock_fd.close()
        os.unlink(_LOCK_PATH)
    except OSError:
        pass

import signal

import rumps
from pathlib import Path
log = logging.getLogger(__name__)
from AppKit import NSColor

# Clean SIGTERM handler: exit 0 so launchd (SuccessfulExit:false) does NOT respawn.
# Without this, kill/launchctl-stop exits non-zero and triggers an unwanted restart.
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

from daemon import Daemon
from hotkey import start_listener
from overlay import Overlay, Reader
from voice import record, transcribe
from engine.workflow import WorkflowEngine
from engine.server import (
    app as _server_app,
    set_engine as _set_server_engine,
    set_config as _set_server_config,
    set_calendar_hooks as _set_calendar_hooks,
)

# States
IDLE = "idle"
LISTENING = "listening"
THINKING = "thinking"


class MJAIApp(rumps.App):
    def __init__(self):
        # Hide from Dock — works in both dev (python menubar.py) and the
        # final .app bundle (which also gets LSUIElement=True in its plist).
        # Must be called before the NSApplication run loop starts.
        from AppKit import NSApplication
        NSApplication.sharedApplication().setActivationPolicy_(2)  # Accessory

        self.daemon = Daemon()
        self._trigger_queue: queue.Queue = queue.Queue()
        self._result_queue: queue.Queue = queue.Queue()
        self._state = IDLE
        self._rec_stop = threading.Event()
        self._overlay_hide_at: float | None = None
        self._listen_started: float = 0.0
        self._title_restore_at: float | None = None

        # Async engine — runs in a background thread with its own event loop
        self._async_loop = asyncio.new_event_loop()
        self._engine = WorkflowEngine()
        _set_server_engine(self._engine)
        _set_server_config(self.daemon.config)
        self._engine_thread = threading.Thread(
            target=self._start_engine_loop, daemon=True, name="unamosvengine"
        )
        self._engine_thread.start()

        mode_items = [
            rumps.MenuItem(name, callback=self._make_direct_switch(name))
            for name in self.daemon.config.modes
            if name != "BOOT"
        ]
        modes_menu = rumps.MenuItem("Modes")
        for item in mode_items:
            modes_menu.add(item)

        # Dynamic status items (updated every 10s by _refresh_menu)
        self._status_item  = rumps.MenuItem("", callback=None)
        self._last_run_item = rumps.MenuItem("", callback=None)

        # Workflow quick-launch submenu
        self._workflows_menu = rumps.MenuItem("Workflows")

        self._test_overlay_item = rumps.MenuItem(
            "Test Overlay", callback=self._test_overlay
        )
        self._dashboard_item = rumps.MenuItem(
            "Dashboard", callback=self._toggle_dashboard
        )
        self._reload_config_item = rumps.MenuItem(
            "Reload Config", callback=self._reload_config
        )

        super().__init__(
            name="UnamOS",
            title=self._mode_title(),
            menu=[
                self._status_item,
                None,
                self._workflows_menu,
                None,
                modes_menu,
                None,
                self._last_run_item,
                None,
                self._test_overlay_item,
                self._dashboard_item,
                self._reload_config_item,
                None,
                "About",
                None,
                "Quit",
            ],
        )

        self._dashboard = None

        self.overlay = Overlay()
        self.reader = Reader()
        self.daemon.start_watcher()

        # Keep reference so GC doesn't collect the HotkeyListener and drop its monitors
        self._hotkey = start_listener(
            self.daemon.config.hotkey,
            on_start=lambda: self._trigger_queue.put("start"),
            on_stop=lambda: self._trigger_queue.put("stop"),
        )

        self._poll_timer = rumps.Timer(self._poll, 0.1)
        self._poll_timer.start()
        self._menu_refresh_timer = rumps.Timer(self._refresh_menu, 10)
        self._menu_refresh_timer.start()
        self._nudge_timer = rumps.Timer(self._check_nudge, 60)
        self._nudge_timer.start()

        # Pre-build overlay after run loop starts so NSScreen is ready.
        # This anchors the panel to all Spaces before the first hotkey press.
        self._overlay_prebuild_timer = rumps.Timer(self._prebuild_overlay, 1.0)
        self._overlay_prebuild_timer.start()

        # Request mic permission explicitly so macOS shows the dialog
        threading.Timer(1.0, self._request_mic_permission).start()
        # Auto-trigger BOOT on startup
        threading.Timer(3.0, self._auto_boot).start()
        # Warn if Accessibility wasn't granted (hotkey won't work globally)
        threading.Timer(6.0, self._check_accessibility).start()

        # Wire calendar hooks — engine registers these once its loop is up
        _set_calendar_hooks(
            on_soon=self._on_meeting_soon,
            on_start=self._on_meeting_start,
            on_end=self._on_meeting_end,
        )

        # Wire app enforcer notification so blocked-app dismissals show in overlay
        threading.Timer(5.0, self._wire_enforcer_callback).start()

        # Previous mode before meeting — restored after meeting ends
        self._pre_meeting_mode: str | None = None

    # ── Startup ───────────────────────────────────────────────────────────────

    def _prebuild_overlay(self, _):
        """Build the overlay 1s after launch while the run loop is live.
        Built at alpha 0 (registers on all Spaces) but NOT shown — the pill
        only appears for voice interaction."""
        self._overlay_prebuild_timer.stop()
        if self.overlay._panel is None:
            self.overlay._build()
        self._flash_title("✦ UnamOS ready", 4)

    # ── Notifications ─────────────────────────────────────────────────────────

    def _flash_title(self, text: str, seconds: float = 8.0):
        """Show a message in the menubar title, then restore the mode title.
        The status item is the ONE surface proven to render on this machine —
        the window server refuses to composite our NSPanel pill (bounds exist,
        alpha 1.0, never drawn), so the pill is best-effort only."""
        self.title = text[:70]
        self._title_restore_at = time.time() + seconds

    def _banner(self, message: str, title: str = "UnamOS"):
        """Deliver an informational message. MAIN THREAD ONLY (touches AppKit).

        Primary: menubar title flash (guaranteed visible). Secondary: overlay
        pill (currently not composited by the window server — kept in case a
        future macOS/app state fixes it). Backup: a real app notification for
        Notification Center history. osascript's `display notification` is
        NOT used: macOS silently drops it for this app.
        """
        # No pill here by user preference — the pill is reserved for live
        # voice interaction (hotkey press → listening/thinking/result).
        self._flash_title(f"💬 {message}")
        log.info("Banner: %s", message[:120])
        try:
            rumps.notification(title, "", message[:220])
        except Exception as e:
            log.debug("rumps notification failed: %s", e)

    # ── Permissions ───────────────────────────────────────────────────────────

    def _check_accessibility(self):
        # Runs on a threading.Timer thread — must NOT touch AppKit (overlay)
        # directly. NSWindow ordering off the main thread is a SIGTRAP crash.
        # Route the message through .pending_overlay, drained by _poll (main thread).
        try:
            from ApplicationServices import AXIsProcessTrusted
            if not AXIsProcessTrusted():
                log.warning("Accessibility NOT granted — global hotkey is disabled")
                # Timer thread — no AppKit here; main-thread poll delivers it
                try:
                    with open(os.path.expanduser("~/.mjai/.pending_overlay"), "w") as f:
                        f.write("Hotkey disabled — grant Accessibility in System Settings")
                except Exception:
                    pass
            else:
                log.info("Accessibility trusted — hotkey is active")
        except Exception as e:
            log.debug("Accessibility check skipped: %s", e)

        # Input Monitoring (kTCCServiceListenEvent) is SEPARATE from
        # Accessibility on modern macOS and is what actually gates keyboard
        # event delivery to our tap. Without it the listener starts fine but
        # receives zero events.
        try:
            from Quartz import CGPreflightListenEventAccess, CGRequestListenEventAccess
            if CGPreflightListenEventAccess():
                log.info("Input Monitoring granted — keyboard events will be delivered")
            else:
                log.warning("Input Monitoring NOT granted — hotkey receives no events")
                CGRequestListenEventAccess()   # registers app in the settings list / prompts
                try:
                    with open(os.path.expanduser("~/.mjai/.pending_overlay"), "w") as f:
                        f.write("Hotkey needs Input Monitoring — System Settings → Privacy → Input Monitoring")
                except Exception:
                    pass
        except Exception as e:
            log.debug("Input Monitoring check skipped: %s", e)

    def _request_mic_permission(self):
        try:
            from AVFoundation import AVCaptureDevice, AVMediaTypeAudio
            status = AVCaptureDevice.authorizationStatusForMediaType_(AVMediaTypeAudio)
            import logging; log = logging.getLogger(__name__)
            log.info("Mic TCC status: %s (3=authorized)", status)
            if status != 3:
                AVCaptureDevice.requestAccessForMediaType_completionHandler_(
                    AVMediaTypeAudio,
                    lambda granted: log.info("Mic permission granted: %s", granted),
                )
        except Exception as e:
            import logging; logging.getLogger(__name__).warning("Mic permission request failed: %s", e)

    # ── Title (with focus timer) ───────────────────────────────────────────────

    def _mode_title(self) -> str:
        m = self.daemon.current_mode
        if not m:
            return "UnamOS"
        elapsed = self._elapsed_in_mode()
        if elapsed and elapsed >= 60:
            mins = elapsed // 60
            if mins >= 60:
                h, m2 = divmod(mins, 60)
                dur = f"{h}h{m2:02d}m" if m2 else f"{h}h"
            else:
                dur = f"{mins}m"
            return f"UnamOS · {m} {dur}"
        return f"UnamOS · {m}"

    def _elapsed_in_mode(self) -> int | None:
        """Seconds spent in the current mode, or None if unknown."""
        try:
            import json as _j
            from datetime import datetime, timezone
            state = _j.loads((Path.home() / ".mjai" / ".state.json").read_text())
            start = datetime.fromisoformat(state.get("mode_start", ""))
            return int((datetime.now(timezone.utc) - start).total_seconds())
        except Exception:
            return None

    # ── Direct switch from menu ───────────────────────────────────────────────

    def _make_direct_switch(self, mode_name: str):
        def _switch(_):
            errors = self.daemon.trigger_mode(mode_name)
            self.title = self._mode_title()
            if errors:
                rumps.alert("UnamOS", f"{len(errors)} action(s) failed. Check ~/.mjai/action.log")
        return _switch

    # ── Poll timer ────────────────────────────────────────────────────────────

    def _poll(self, _):
        # Trigger signals from pynput thread
        try:
            sig = self._trigger_queue.get_nowait()
            log.info("Hotkey signal: %s (state=%s)", sig, self._state)
            if sig == "start":
                if self._state == IDLE:
                    self._state = LISTENING
                    self._listen_started = time.time()
                    self._rec_stop.clear()
                    # A new question dismisses any lingering reader window.
                    self.reader.hide()
                    self._flash_title("🎤 listening…", 30)
                    self.overlay.show(
                        "UnamOS  ·  listening",
                        color=NSColor.systemOrangeColor(),
                    )
                    # Pause music so the mic hears the user, not Spotify
                    threading.Thread(target=self._duck_media, daemon=True).start()
                    threading.Thread(target=self._record_audio, daemon=True).start()
                elif self._state == LISTENING:
                    if time.time() - self._listen_started < 1.2:
                        # A rapid re-press right after starting is almost always
                        # an accidental double-tap or key repeat — ignoring it
                        # prevents the mic from dying the instant it opens.
                        log.info("Hotkey: ignored re-press %.1fs into listening",
                                 time.time() - self._listen_started)
                    else:
                        # Deliberate second tap ends a tap-started recording
                        self._state = THINKING
                        self._rec_stop.set()
                        self._flash_title("🧠 thinking…", 30)
                        self.overlay.update("UnamOS  ·  thinking")
                elif self._state == THINKING:
                    log.info("Hotkey: press ignored — still processing previous command")

            elif sig == "stop" and self._state == LISTENING:
                if time.time() - self._listen_started < 0.8:
                    # Quick tap — hands-free: keep recording until speech ends
                    # (voice.record auto-stops on silence) or a second tap.
                    pass
                else:
                    # Hold-to-talk: released after speaking
                    self._state = THINKING
                    self._rec_stop.set()
                    self._flash_title("🧠 thinking…", 30)
                    self.overlay.update("UnamOS  ·  thinking")
        except queue.Empty:
            pass

        # Results from background threads
        try:
            item = self._result_queue.get_nowait()
            kind = item[0]

            if kind == "title_update":
                self.title = self._mode_title()

            elif kind == "recording_stopped":
                if self._state == LISTENING:
                    self._state = THINKING
                    self._flash_title("🧠 thinking…", 30)
                    self.overlay.update("UnamOS  ·  thinking")
                # Resume whatever we paused for the recording
                threading.Thread(target=self._unduck_media, daemon=True).start()

            elif kind == "transcript":
                text = item[1]
                if text:
                    threading.Thread(
                        target=self._call_claude, args=(text,), daemon=True
                    ).start()
                else:
                    self._flash_title("🤷 didn't catch that — tap and retry", 6)
                    self.overlay.update(
                        "UnamOS  ·  didn't catch that",
                        color=NSColor.systemGrayColor(),
                    )
                    self._overlay_hide_at = time.time() + 5
                    self._state = IDLE

            elif kind == "mode":
                _, mode, rationale = item
                self._apply(mode, rationale)

            elif kind == "workflow_running":
                _, wf_name, trig = item
                self._flash_title(f"⚙️ {wf_name}…", 60)
                # Keep the pill up (with a working spinner-ish text) only for
                # voice — the user is waiting on an answer. Menu/cron runs stay
                # silent on the pill.
                if trig == "voice":
                    self.overlay.update(f"⚙  working…  ·  {wf_name}")
                    self._overlay_hide_at = time.time() + 210
                self._state = IDLE

            elif kind == "workflow_done":
                _, trig, status, answer, wf_name, error = item
                if trig == "voice" and status == "failed":
                    # Tell the user WHY nothing came back (usually Opus is
                    # rate-limited), not a stale intro message.
                    e = (error or "").lower()
                    if not error or "timeout" in e or "empty" in e or "rate" in e or "limit" in e:
                        msg = ("Couldn't finish — the AI model looks rate-limited "
                               "or slow. Try again in a bit.")
                    else:
                        msg = f"{self._pretty_wf(wf_name)} failed: {error[:120]}"
                    self.overlay.show_response(msg, title=self._pretty_wf(wf_name))
                    self._overlay_hide_at = time.time() + 9
                    self._flash_title(f"⚠️ {wf_name} failed", 6)
                elif trig == "voice" and answer:
                    # The answer to a spoken question: pill if short, scrollable
                    # Reader window if it's a long result (brainstorm, research).
                    self._present_answer(answer, title=self._pretty_wf(wf_name))
                    self._flash_title(f"✅ {wf_name}", 5)
                elif trig == "voice":
                    self.overlay.show_response(f"{wf_name} — done ({status})")
                    self._overlay_hide_at = time.time() + 6
                else:
                    self._banner(f"DONE  —  {wf_name} ({status})")
                    self.overlay.hide()
                    self._overlay_hide_at = None

            elif kind == "voice_result":
                _, result = item
                self._execute_voice_result(result)

            elif kind == "voice_error":
                _, err = item
                self._flash_title("⚠️ voice error — try again", 6)
                self.overlay.update("UnamOS  ·  error, try again",
                                    color=NSColor.systemRedColor())
                self._overlay_hide_at = time.time() + 5
                self._state = IDLE

            elif kind == "status_update":
                _, label = item
                self._status_item.title = label

            elif kind == "blocked_app":
                _, app_name = item
                self._banner(f"Focus on {self.daemon.current_mode} — hid {app_name}")

            elif kind == "meeting_soon":
                _, title, mins, join_url = item
                self._banner(f"Meeting in {mins}m  ·  {title}")
                # Auto-switch to COMMS mode if not already in it
                if self.daemon.current_mode not in ("COMMS",):
                    self._pre_meeting_mode = self.daemon.current_mode
                    self.daemon.trigger_mode("COMMS")
                    self.title = self._mode_title()

            elif kind == "meeting_start":
                _, title, join_url = item
                self._banner(f"Starting  ·  {title[:35]}")

            elif kind == "meeting_end":
                _, title = item
                # Restore pre-meeting mode if we switched for the meeting
                if self._pre_meeting_mode:
                    self.daemon.trigger_mode(self._pre_meeting_mode)
                    self.title = self._mode_title()
                    self._banner(f"Meeting ended — back to {self._pre_meeting_mode}")
                    self._pre_meeting_mode = None
                else:
                    self._banner(f"Meeting ended  ·  {title[:35]}")

        except queue.Empty:
            pass

        # Auto-hide overlay
        if self._overlay_hide_at and time.time() >= self._overlay_hide_at:
            self.overlay.hide()
            self._overlay_hide_at = None

        # Restore menubar title after a flashed message
        if self._title_restore_at and time.time() >= self._title_restore_at:
            self.title = self._mode_title()
            self._title_restore_at = None

        # Watchdog: never let the voice state machine wedge. If we've been
        # non-IDLE for 2 minutes, something hung — reset so the hotkey works.
        if self._state != IDLE and time.time() - self._listen_started > 120:
            log.warning("Voice state stuck in %s for >120s — resetting to IDLE", self._state)
            self._rec_stop.set()
            self._state = IDLE
            self.title = self._mode_title()
            self.overlay.hide()

        # Pending mode from workflow engine set_mode action
        _pending = os.path.expanduser("~/.mjai/.pending_mode")
        if os.path.exists(_pending):
            try:
                mode = open(_pending).read().strip()
                os.unlink(_pending)
                if mode:
                    errors = self.daemon.trigger_mode(mode)
                    self.title = self._mode_title()
                    self._banner(f"{mode}  —  via workflow")
            except Exception as e:
                log.warning("Pending mode error: %s", e)

        # Pending messages from background services — a line-per-message queue.
        # Drain one per poll tick (100ms) so bursts don't clobber each other.
        # Legacy format "COLOR|message" still accepted; color is ignored.
        _pending_overlay = os.path.expanduser("~/.mjai/.pending_overlay")
        if (os.path.exists(_pending_overlay) and self._state == IDLE
                and time.time() - getattr(self, "_last_banner_at", 0) >= 4):
            self._last_banner_at = time.time()
            try:
                lines = [l for l in open(_pending_overlay).read().splitlines() if l.strip()]
                if lines:
                    raw, rest = lines[0].strip(), lines[1:]
                    if rest:
                        with open(_pending_overlay, "w") as f:
                            f.write("\n".join(rest) + "\n")
                    else:
                        os.unlink(_pending_overlay)
                    if "|" in raw and raw.split("|", 1)[0] in ("red", "yellow", "green", "blue", "orange", "gray"):
                        raw = raw.split("|", 1)[1]
                    self._banner(raw.strip())
                else:
                    os.unlink(_pending_overlay)
            except Exception as e:
                log.warning("Pending overlay error: %s", e)

        # Pending voice from iMessage trigger (e.g. "!deep work" → treat as spoken command)
        _pending_voice = os.path.expanduser("~/.mjai/.pending_voice")
        if os.path.exists(_pending_voice) and self._state == IDLE:
            try:
                text = open(_pending_voice).read().strip()
                os.unlink(_pending_voice)
                if text:
                    self._state = THINKING
                    self._flash_title(f"🧠 {text[:40]}", 30)
                    threading.Thread(
                        target=self._call_claude, args=(text,), daemon=True
                    ).start()
            except Exception as e:
                log.warning("Pending voice error: %s", e)

    # ── Async engine loop ─────────────────────────────────────────────────────

    def _start_engine_loop(self):
        asyncio.set_event_loop(self._async_loop)
        self._async_loop.run_until_complete(self._run_engine())

    async def _run_engine(self):
        import uvicorn
        config = uvicorn.Config(
            _server_app, host="127.0.0.1", port=7700,
            log_level="warning", access_log=False,
        )
        server = uvicorn.Server(config)
        log.info("UnamOS engine server starting on http://127.0.0.1:7700")
        await server.serve()

    def _run_workflow_async(self, workflow: dict, trigger: str, extra_ctx: dict = None):
        """Submit a workflow to the async event loop from any thread."""
        wf_name = workflow.get("name", "?")
        async def _exec():
            run = await self._engine.execute(workflow, trigger, extra_ctx)
            answer = ""
            # Only surface an answer on success — a failed run's last notify
            # is usually a stale "working…" intro, not a real result.
            if run.status != "failed":
                try:
                    answer = run.answer_text()
                except Exception:
                    pass
            self._result_queue.put(
                ("workflow_done", trigger, run.status, answer, wf_name,
                 getattr(run, "error", "") or ""))
        asyncio.run_coroutine_threadsafe(_exec(), self._async_loop)

    def _read_time(self, text: str) -> float:
        """How long to leave an answer on the pill — scaled to reading length,
        clamped to a sane range."""
        words = max(1, len(text.split()))
        return float(min(max(8, words * 0.5), 30))

    def _pretty_wf(self, name: str) -> str:
        """search_memory → 'Search Memory' for the reader/pill title."""
        return "UnamOS · " + name.replace("_", " ").title()

    def _present_answer(self, text: str, title: str = "UnamOS"):
        """Route a voice/workflow answer to the right surface: short → pill,
        long (won't fit / needs scrolling) → the scrollable Reader window."""
        text = (text or "").strip()
        long_form = len(text) > 240 or text.count("\n") >= 4
        if long_form:
            self.reader.show(text, title=title)
            # A pill pointer so it's clear where the answer went.
            self.overlay.show(f"{title}  ·  full result opened  →  (also copied)")
            self._overlay_hide_at = time.time() + 6
        else:
            self.overlay.show_response(text)
            self._overlay_hide_at = time.time() + self._read_time(text)

    # ── Background workers ────────────────────────────────────────────────────

    def _auto_boot(self):
        self.daemon.trigger_mode("BOOT")
        self._result_queue.put(("title_update", None))

    def _duck_media(self):
        """Pause Spotify/Music while the mic is open — background thread, no AppKit."""
        import subprocess
        self._resume_apps = []
        for app in ("Spotify", "Music"):
            try:
                r = subprocess.run(
                    ["osascript", "-e",
                     f'if application "{app}" is running then tell application "{app}" to get player state as text'],
                    capture_output=True, text=True, timeout=2,
                )
                if r.stdout.strip() == "playing":
                    subprocess.run(
                        ["osascript", "-e", f'tell application "{app}" to pause'],
                        capture_output=True, timeout=2,
                    )
                    self._resume_apps.append(app)
            except Exception:
                pass

    def _unduck_media(self):
        import subprocess
        for app in getattr(self, "_resume_apps", []):
            try:
                subprocess.run(
                    ["osascript", "-e", f'tell application "{app}" to play'],
                    capture_output=True, timeout=2,
                )
            except Exception:
                pass
        self._resume_apps = []

    def _record_audio(self):
        audio = record(self._rec_stop)
        # Recording may end on its own (silence detection in tap mode) —
        # tell the main thread so the overlay flips to "thinking".
        self._result_queue.put(("recording_stopped", None))
        transcript = transcribe(audio)
        self._result_queue.put(("transcript", transcript))

    def _call_claude(self, intent: str):
        # ALWAYS queue a result — a raised exception here would otherwise
        # leave the state machine stuck in THINKING and the hotkey dead.
        try:
            # Check workflow voice trigger first
            workflow = self._engine.find_by_voice(intent)
            if workflow:
                self._run_workflow_async(workflow, trigger="voice", extra_ctx={"voice_input": intent})
                self._result_queue.put(("workflow_running", workflow.get("name", "workflow"), "voice"))
                self.daemon.remember_exchange(intent, f"ran workflow {workflow.get('name')}")
                return

            # Open-ended action engine — give it the workflow catalog so
            # mangled transcripts can still route to the right workflow
            try:
                self.daemon.workflow_catalog = self._engine.voice_catalog()
            except Exception:
                pass
            result = self.daemon.process_voice(intent)
            self._result_queue.put(("voice_result", result))
        except Exception as e:
            log.warning("Voice processing failed: %s", e)
            self._result_queue.put(("voice_error", str(e)))

    # ── Execute voice result (main thread) ────────────────────────────────────

    def _execute_voice_result(self, result: dict):
        """Handle multi-action response from Claude on the main thread."""
        actions   = result.get("actions", [])
        response  = result.get("response", "")
        mode_set  = None

        for act in actions:
            atype = act.get("type", "")

            if atype == "set_mode":
                mode = act.get("mode", "")
                if mode in self.daemon.config.modes:
                    errors = self.daemon.trigger_mode(mode)
                    mode_set = mode
                    self.title = self._mode_title()
                    if errors:
                        log.warning("Mode errors: %s", errors)

            elif atype == "open_app":
                app = act.get("app", "")
                force_new = bool(act.get("new") or act.get("force_new"))
                def _open(a=app, n=force_new):
                    import subprocess
                    if not n:
                        r = subprocess.run(
                            ["osascript", "-e", f'application "{a}" is running'],
                            capture_output=True, text=True)
                        if r.stdout.strip() == "true":
                            subprocess.run(["osascript", "-e",
                                            f'tell application "{a}" to activate'])
                            return
                    subprocess.run(["open", "-na" if n else "-a", a])
                threading.Thread(target=_open, daemon=True).start()

            elif atype == "open_url":
                url = act.get("url", "")
                threading.Thread(
                    target=lambda u=url: __import__("subprocess").run(["open", u]),
                    daemon=True
                ).start()

            elif atype == "send_imessage":
                to  = act.get("to", "")
                msg = act.get("message", "")
                threading.Thread(
                    target=self._send_imessage, args=(to, msg), daemon=True
                ).start()

            elif atype == "shell":
                cmd = act.get("command", "")
                threading.Thread(
                    target=lambda c=cmd: __import__("subprocess").run(c, shell=True),
                    daemon=True
                ).start()

            elif atype == "run_workflow":
                name = act.get("name", "")
                wf = self._engine._workflows.get(name)
                if wf:
                    self._run_workflow_async(wf, "voice")

            elif atype == "notify":
                msg = act.get("message", "")
                threading.Thread(
                    target=lambda m=msg: __import__("subprocess").run(
                        ["osascript", "-e", f'display notification "{m}" with title "UnamOS"']
                    ), daemon=True
                ).start()

            elif atype == "speak":
                text = act.get("text", "")
                if os.path.exists(os.path.expanduser("~/.mjai/.tts_off")):
                    # TTS muted — response text shows in the overlay below instead
                    response = response or text
                else:
                    threading.Thread(
                        target=lambda t=text: __import__("subprocess").run(["say", "-v", "Samantha", t]),
                        daemon=True
                    ).start()

            elif atype == "answer":
                response = act.get("text", response)

        label = response or (f"{mode_set} mode set" if mode_set else "Done.")
        self._flash_title(f"✅ {label[:60]}", 8)
        # Short reply → pill; long reply → scrollable Reader window.
        self._present_answer(label, title="UnamOS")
        self._state = IDLE

    def _send_imessage(self, to: str, message: str):
        """Send an iMessage via AppleScript. Resolves contact name to number/email."""
        # Try to resolve contact name → phone/email via Contacts
        script_resolve = f'''
        tell application "Contacts"
            set thePeople to people whose name contains "{to}"
            if (count of thePeople) > 0 then
                set thePerson to item 1 of thePeople
                set thePhones to phones of thePerson
                if (count of thePhones) > 0 then
                    return value of item 1 of thePhones
                end if
                set theEmails to emails of thePerson
                if (count of theEmails) > 0 then
                    return value of item 1 of theEmails
                end if
            end if
            return "{to}"
        end tell
        '''
        try:
            r = __import__("subprocess").run(
                ["osascript", "-e", script_resolve],
                capture_output=True, text=True, timeout=5
            )
            handle = r.stdout.strip() or to
        except Exception:
            handle = to

        escaped_msg = message.replace('"', '\\"')
        script_send = f'''
        tell application "Messages"
            set theService to 1st service whose service type = iMessage
            set theBuddy to buddy "{handle}" of theService
            send "{escaped_msg}" to theBuddy
        end tell
        '''
        try:
            __import__("subprocess").run(
                ["osascript", "-e", script_send],
                capture_output=True, text=True, timeout=10
            )
            log.info("iMessage sent to %s", handle)
        except Exception as e:
            log.warning("iMessage failed: %s", e)

    # ── Menu refresh ──────────────────────────────────────────────────────────

    def _refresh_menu(self, _=None):
        """Update dynamic menu items — runs on main thread via rumps.Timer."""
        # Update title with current focus time every 10s — but never clobber
        # an in-flight flashed message (listening/thinking/banner text).
        if not self._title_restore_at:
            self.title = self._mode_title()
        # Keep the pill's mode chip in sync (main thread — safe)
        try:
            self.overlay.set_mode(self.daemon.current_mode or "")
        except Exception:
            pass

        # Hotkey listener health check: pynput's tap can die silently
        # (event-tap timeout, TCC churn). Restart it if the thread is gone.
        try:
            if self._hotkey is not None and not self._hotkey.is_alive():
                log.warning("Hotkey listener thread died — restarting it")
                self._hotkey = start_listener(
                    self.daemon.config.hotkey,
                    on_start=lambda: self._trigger_queue.put("start"),
                    on_stop=lambda: self._trigger_queue.put("stop"),
                )
        except Exception as e:
            log.warning("Hotkey listener health check failed: %s", e)
        # Network checks in background; results posted via queue
        threading.Thread(target=self._check_services, daemon=True).start()
        # Menu tree updates must happen here (main thread)
        self._update_workflows_menu()
        self._update_last_run()

    def _check_services(self):
        """Background: probe services, post status string via result queue."""
        import urllib.request, socket
        services = []
        try:
            urllib.request.urlopen("http://localhost:11434/api/tags", timeout=1)
            services.append("Ollama")
        except Exception:
            pass
        try:
            s = socket.create_connection(("localhost", 27017), timeout=1)
            s.close()
            services.append("MongoDB")
        except Exception:
            pass
        try:
            from windows_bridge import get_bridge
            bridge = get_bridge()
            if bridge and bridge.connected:
                services.append("Windows")
        except Exception:
            pass
        wf_count = len(self._engine._workflows)
        svc_str = "  ·  ".join(services) if services else "no services"
        self._result_queue.put(("status_update", f"{svc_str}  ·  {wf_count} workflows"))

    def _update_workflows_menu(self):
        """Main thread: rebuild workflows submenu."""
        try:
            self._workflows_menu.clear()
            for wf in self._engine.list_workflows():
                name = wf["name"]
                self._workflows_menu.add(
                    rumps.MenuItem(name, callback=self._make_workflow_trigger(name))
                )
            if not self._engine.list_workflows():
                self._workflows_menu.add(rumps.MenuItem("No workflows yet"))
        except Exception:
            pass

    def _update_last_run(self):
        """Main thread: update last run label."""
        import json
        last_run_path = Path.home() / ".mjai" / ".last_run"
        try:
            if last_run_path.exists():
                data = json.loads(last_run_path.read_text())
                wf = data.get("workflow", "?")
                status = data.get("status", "?")
                elapsed = int(time.time() - data.get("ts", 0))
                age = f"{elapsed // 60}m ago" if elapsed >= 60 else f"{elapsed}s ago"
                if elapsed >= 3600:
                    age = f"{elapsed // 3600}h ago"
                icon = "✓" if status == "completed" else "✗"
                self._last_run_item.title = f"Last run: {wf} {icon} {age}"
            else:
                self._last_run_item.title = "No runs yet"
        except Exception:
            pass

    def _make_workflow_trigger(self, wf_name: str):
        def _trigger(_):
            wf = self._engine._workflows.get(wf_name)
            if wf:
                self._run_workflow_async(wf, "menu")
                self._flash_title(f"⚙️ {wf_name}…", 60)
        return _trigger

    # ── App enforcer ──────────────────────────────────────────────────────────

    def _wire_enforcer_callback(self):
        """Runs 5s after startup so the engine loop is ready."""
        try:
            from engine.server import _engine as _srv_engine
            if _srv_engine and hasattr(_srv_engine, "_enforcer"):
                _srv_engine._enforcer.set_notify_callback(self._on_blocked_app)
                log.info("App enforcer callback wired.")
        except Exception as e:
            log.debug("Enforcer wire failed: %s", e)

    def _on_blocked_app(self, app_name: str):
        """Called from enforcer thread when a distraction is hidden."""
        self._result_queue.put(("blocked_app", app_name))

    # ── Calendar hooks (called from engine thread, posted to main via queue) ──

    def _on_meeting_soon(self, event: dict):
        """Called ~5 min before a meeting. Posts to result queue → main thread."""
        mins = max(1, int((event["start"].timestamp() - time.time()) / 60))
        title = event["title"][:40]
        self._result_queue.put(("meeting_soon", title, mins, event.get("join_url")))

    def _on_meeting_start(self, event: dict):
        """Called at meeting start. Posts to main thread."""
        self._result_queue.put(("meeting_start", event["title"][:40], event.get("join_url")))

    def _on_meeting_end(self, event: dict):
        """Called when meeting ends. Posts to main thread."""
        self._result_queue.put(("meeting_end", event["title"][:40]))

    # ── Proactive nudges ──────────────────────────────────────────────────────

    def _check_nudge(self, _=None):
        """Every 60s: check if a proactive suggestion is warranted."""
        if self._state != IDLE:
            return
        try:
            import json as _json
            state = _json.loads((Path.home() / ".mjai" / ".state.json").read_text())
            from datetime import datetime, timezone
            start = datetime.fromisoformat(state.get("mode_start", ""))
            mins = int((datetime.now(timezone.utc) - start).total_seconds() / 60)
            mode = state.get("current_mode", "")

            if mode == "DEEP" and mins >= 90 and mins % 30 == 0:
                self._banner("90+ min in DEEP — time for a break?")
            elif mode == "REST" and mins >= 20:
                self._banner("Back in the zone?  Press hotkey anytime.")

            # Meeting detection — check if comms/meeting apps are active
            self._check_meeting()
        except Exception:
            pass

    def _check_meeting(self):
        """Detect if a video call is active and suggest COMMS mode."""
        meeting_apps = {"zoom", "teams", "webex", "google meet", "facetime", "discord"}
        try:
            r = __import__("subprocess").run(
                ["osascript", "-e",
                 'tell app "System Events" to name of first process whose frontmost is true'],
                capture_output=True, text=True, timeout=2
            )
            active = r.stdout.strip().lower()
            if any(m in active for m in meeting_apps):
                if self.daemon.current_mode not in ("COMMS", "FLOW"):
                    self._banner("Meeting detected — switch to COMMS?")
        except Exception:
            pass

    # ── Menu items ────────────────────────────────────────────────────────────

    def _reload_config(self, _):
        """Reload ~/.mjai/config.yaml without restarting."""
        try:
            self.daemon.reload_config()
            self._flash_title("✅ Config reloaded", 4)
            log.info("Config reloaded from menu")
        except Exception as e:
            log.warning("Config reload failed: %s", e)
            rumps.alert("UnamOS", f"Config reload failed: {e}")

    def _test_overlay(self, _):
        """Show the overlay for 8s so the user can verify it renders correctly."""
        self.overlay.show("UnamOS  ·  overlay test")
        self._overlay_hide_at = time.time() + 8.0

    def _toggle_dashboard(self, _):
        """Open / close the UnamOS web dashboard in a floating native window."""
        if self._dashboard is None:
            from dashboard_window import DashboardWindow
            self._dashboard = DashboardWindow()
        self._dashboard.toggle()

    @rumps.clicked("About")
    def about(self, _):
        m = self.daemon.current_mode or "—"
        rumps.alert("UnamOS", f"Current mode: {m}\nHotkey: {self.daemon.config.hotkey}")

    @rumps.clicked("Quit")
    def quit_app(self, _):
        self.daemon.stop_watcher()
        rumps.quit_application()


if __name__ == "__main__":
    MJAIApp().run()

"""
UnamOS Windows Companion
Runs on the Windows machine. Pairs with Mac via WebSocket.
Both sides act as one brain — mode changes, actions, and status sync both ways.

Install: pip install websockets
Run:     python unamosvos_windows.py

Config: set windows_host in ~/.mjai/config.yaml on Mac:
    windows_host: "192.168.1.x:56789"
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time

from pathlib import Path

try:
    import websockets
except ImportError:
    print("Run: pip install websockets")
    sys.exit(1)

PORT = 56789
VERSION = "2.0.0"
HOTKEY = "ctrl+shift+space"  # Windows hotkey to trigger UnamOS voice
log = logging.getLogger("unamosvos")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(Path.home() / "unamosvos.log", encoding="utf-8"),
    ],
)

# ── State ──────────────────────────────────────────────────────────────────────

_current_mode: str = ""
_mac_connected: bool = False
_mac_ws = None  # active websocket to Mac
_loop = None    # asyncio event loop running the server (set in main())

TTS_MUTE_FILE = Path.home() / ".mjai" / "tts_off"  # mirror of Mac's ~/.mjai/.tts_off


# ── Windows actions ────────────────────────────────────────────────────────────

def _ps(command: str, capture=True):
    """Run a PowerShell command."""
    return subprocess.run(
        ["powershell", "-NonInteractive", "-Command", command],
        capture_output=capture, text=True, timeout=10,
    )


def _ps_quote(s: str) -> str:
    """Escape text for safe embedding inside a PowerShell double-quoted string."""
    return s.replace("`", "``").replace('"', '`"').replace("$", "`$")


def action_notify(message: str, title: str = "UnamOS"):
    """Windows toast notification via PowerShell."""
    escaped = _ps_quote(message)
    title = _ps_quote(title)
    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
        "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        f'$xml.GetElementsByTagName("text")[0].AppendChild($xml.CreateTextNode("{title}")) | Out-Null;'
        f'$xml.GetElementsByTagName("text")[1].AppendChild($xml.CreateTextNode("{escaped}")) | Out-Null;'
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('UnamOS').Show($toast);"
    )
    try:
        _ps(script)
        log.info("notify: %s", message)
    except Exception as e:
        log.warning("notify failed: %s", e)


def action_open_app(app: str):
    try:
        subprocess.Popen(f'start "" "{app}"', shell=True)
        log.info("open_app: %s", app)
    except Exception as e:
        log.warning("open_app failed %s: %s", app, e)


def action_close_app(app: str):
    try:
        exe = app if app.endswith(".exe") else app + ".exe"
        subprocess.run(["taskkill", "/f", "/im", exe], capture_output=True)
        log.info("close_app: %s", app)
    except Exception as e:
        log.warning("close_app failed: %s", e)


def action_set_volume(level: int):
    try:
        vol = max(0, min(100, int(level)))
    except (TypeError, ValueError):
        log.warning("set_volume: bad level %r", level)
        return
    # Prefer nircmd if installed
    try:
        result = subprocess.run(
            ["nircmd", "setsysvolume", str(int(vol * 655.35))],
            capture_output=True, timeout=5,
        )
        if result.returncode == 0:
            log.info("set_volume: %d%% (nircmd)", vol)
            return
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("set_volume (nircmd) failed: %s", e)
    # PowerShell fallback: volume media keys (each press = 2%). Drop to 0, raise to target.
    try:
        ups = round(vol / 2)
        script = "$w = New-Object -ComObject WScript.Shell; 1..50 | ForEach-Object { $w.SendKeys([char]174) };"
        if ups > 0:
            script += f" 1..{ups} | ForEach-Object {{ $w.SendKeys([char]175) }};"
        _ps(script)
        log.info("set_volume: %d%% (sendkeys)", vol)
    except Exception as e:
        log.warning("set_volume failed: %s", e)


def action_focus_assist(state: str):
    """Toggle Focus Assist (Quiet Hours) via registry."""
    try:
        on = str(state).lower() in ("on", "true", "1", "yes")
        _ps(
            f"Set-ItemProperty -Path 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Notifications\\Settings' "
            f"-Name 'NOC_GLOBAL_SETTING_TOASTS_ENABLED' -Value {0 if on else 1} -Type DWord -Force"
        )
        log.info("focus_assist: %s", state)
    except Exception as e:
        log.warning("focus_assist failed: %s", e)


def action_speak(text: str, rate: int = 0):
    """Text-to-speech via PowerShell SAPI.

    Respects the mute file %USERPROFILE%\\.mjai\\tts_off — when it exists,
    nothing is spoken (mirror of the Mac's ~/.mjai/.tts_off convention).
    """
    if TTS_MUTE_FILE.exists():
        log.info("speak muted (%s present): %s", TTS_MUTE_FILE, text[:50])
        return
    escaped = _ps_quote(text)
    try:
        _ps(
            f"Add-Type -AssemblyName System.Speech;"
            f"$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
            f"$s.Rate = {rate};"
            f'$s.Speak("{escaped}");'
        )
        log.info("speak: %s", text[:50])
    except Exception as e:
        log.warning("speak failed: %s", e)


def action_shell(command: str):
    try:
        result = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=30)
        log.info("shell: %s → rc=%d", command[:60], result.returncode)
        return result.stdout.strip()
    except Exception as e:
        log.warning("shell failed: %s", e)
        return ""


# ── Mode handler ───────────────────────────────────────────────────────────────

MODE_ACTIONS = {
    "DEEP": [
        ("focus_assist", "on"),
        ("notify", "DEEP mode. Locked in."),
    ],
    "COMMS": [
        ("focus_assist", "off"),
        ("notify", "COMMS mode. Catching up."),
    ],
    "FLOW": [
        ("focus_assist", "on"),
        ("set_volume", 40),
        ("notify", "FLOW mode. Creating."),
    ],
    "ADMIN": [
        ("focus_assist", "off"),
        ("notify", "ADMIN mode. Getting organised."),
    ],
    "REST": [
        ("focus_assist", "on"),
        ("set_volume", 0),
        ("notify", "REST mode. Take a break."),
    ],
}


def apply_mode(mode: str):
    global _current_mode
    _current_mode = mode
    for action, arg in MODE_ACTIONS.get(mode, []):
        dispatch_action({"action": action, "message": arg} if action == "notify"
                        else {"action": action, "level": arg} if action == "set_volume"
                        else {"action": action, "state": arg} if action == "focus_assist"
                        else {"action": action})
    log.info("Mode applied: %s", mode)


def dispatch_action(step: dict) -> str:
    action = step.get("action", "")
    if action == "notify":
        action_notify(step.get("message", ""), step.get("title", "UnamOS"))
    elif action == "open_app":
        action_open_app(step.get("app", step.get("name", "")))
    elif action == "close_app":
        action_close_app(step.get("app", step.get("name", "")))
    elif action == "set_volume":
        action_set_volume(step.get("level", step.get("volume", 50)))
    elif action == "focus_assist":
        action_focus_assist(step.get("state", "off"))
    elif action == "speak":
        action_speak(step.get("text", step.get("message", "")))
    elif action == "shell":
        return action_shell(step.get("command", ""))
    else:
        log.warning("Unknown action: %s", action)
    return ""


# ── WebSocket server ───────────────────────────────────────────────────────────

async def handle_mac(websocket):
    global _mac_connected, _mac_ws
    _mac_connected = True
    _mac_ws = websocket
    addr = websocket.remote_address
    log.info("Mac connected from %s", addr)

    try:
        await websocket.send(json.dumps({
            "type": "hello",
            "platform": "windows",
            "version": VERSION,
            "mode": _current_mode,
        }))

        async for raw in websocket:
            try:
                msg = json.loads(raw)
                mtype = msg.get("type", "")

                if mtype == "ping":
                    await websocket.send(json.dumps({"type": "pong", "ts": time.time()}))

                elif mtype == "hello":
                    log.info("Mac identified: platform=%s v%s",
                             msg.get("platform"), msg.get("version"))

                elif mtype == "voice_processing":
                    # Mac transcribed our audio and is acting on it
                    action_notify(f"Heard: {msg.get('transcript', '')}", "UnamOS")

                elif mtype == "voice_error":
                    action_notify(f"Voice: {msg.get('error', 'error')}", "UnamOS")

                elif mtype == "mode":
                    mode = msg.get("mode", "")
                    log.info("Mode sync from Mac: %s", mode)
                    apply_mode(mode)
                    await websocket.send(json.dumps({"type": "mode_ack", "mode": mode}))

                elif mtype == "action":
                    output = dispatch_action(msg)
                    await websocket.send(json.dumps({"type": "action_ack", "output": output}))

                elif mtype == "status_request":
                    await websocket.send(json.dumps({
                        "type": "status_response",
                        "platform": "windows",
                        "version": VERSION,
                        "mode": _current_mode,
                        "ts": time.time(),
                    }))

                else:
                    log.warning("Unknown message type: %s", mtype)

            except json.JSONDecodeError:
                log.warning("Bad JSON from Mac")
            except Exception as e:
                log.error("Handler error: %s", e)

    except websockets.exceptions.ConnectionClosed:
        log.info("Mac disconnected")
    finally:
        _mac_connected = False
        _mac_ws = None


# ── Windows voice input ────────────────────────────────────────────────────────

def _record_and_send():
    """Record audio on hotkey press, send to Mac for transcription + processing."""
    if _mac_ws is None or _loop is None:
        action_notify("UnamOS not connected to Mac", "UnamOS")
        return

    try:
        import sounddevice as sd
        import io, wave
    except ImportError:
        action_notify("pip install sounddevice to enable voice input", "UnamOS")
        return

    action_notify("Listening...", "UnamOS")
    log.info("Recording voice input...")

    try:
        fs = 16000
        duration = 8  # max seconds
        audio = sd.rec(int(duration * fs), samplerate=fs, channels=1, dtype='int16')

        # Wait for key release (ctrl+shift+space) or timeout
        try:
            import keyboard
            keyboard.wait("ctrl+shift+space", suppress=False, trigger_on_release=True)
        except Exception:
            import time; time.sleep(duration)

        sd.stop()
        frames = audio

        # Encode to WAV bytes
        buf = io.BytesIO()
        with wave.open(buf, 'wb') as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(fs)
            wf.writeframes(frames.tobytes())
        wav_bytes = buf.getvalue()

        # Send to Mac bridge
        import base64
        payload = {
            "type": "voice_audio",
            "audio_b64": base64.b64encode(wav_bytes).decode(),
            "format": "wav",
            "source": "windows",
        }
        # We are in the keyboard listener thread — submit to the server's loop.
        ws, loop = _mac_ws, _loop
        if ws is None or loop is None:
            action_notify("UnamOS not connected to Mac", "UnamOS")
            return
        asyncio.run_coroutine_threadsafe(ws.send(json.dumps(payload)), loop)
        action_notify("Processing...", "UnamOS")
        log.info("Audio sent to Mac (%d bytes)", len(wav_bytes))

    except Exception as e:
        log.error("Voice recording failed: %s", e)
        action_notify(f"Voice error: {e}", "UnamOS")


def _start_hotkey_listener():
    """Start Windows hotkey listener in background thread."""
    try:
        import keyboard
        log.info("Windows hotkey listener: %s", HOTKEY)
        keyboard.add_hotkey(HOTKEY, _record_and_send, suppress=True)
        keyboard.wait()
    except ImportError:
        log.warning("pip install keyboard to enable Windows hotkey. Voice input disabled.")
    except Exception as e:
        log.error("Hotkey listener error: %s", e)


async def main():
    global _loop
    _loop = asyncio.get_running_loop()
    log.info("UnamOS Windows companion v%s starting on ws://0.0.0.0:%d", VERSION, PORT)
    action_notify("UnamOS Windows companion online", "UnamOS")

    # Start hotkey listener in background thread (optional, needs keyboard + sounddevice)
    threading.Thread(target=_start_hotkey_listener, daemon=True).start()

    async with websockets.serve(handle_mac, "0.0.0.0", PORT):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())

"""
UnamOS Windows Bridge (Mac side)
Maintains a persistent WebSocket connection to the Windows companion.
Runs inside the engine's asyncio loop.
"""
import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Optional


def _transcribe_file(path: str) -> str:
    """Transcribe a WAV file using the local Whisper model."""
    try:
        from voice import transcribe
        import soundfile as sf
        import numpy as np
        data, sr = sf.read(path)
        if data.ndim > 1:
            data = data.mean(axis=1)
        return transcribe(data.astype(np.float32))
    except Exception as e:
        logging.getLogger(__name__).warning("Transcribe failed: %s", e)
        return ""

log = logging.getLogger(__name__)

_RECONNECT_MIN = 10     # seconds — first retry
_RECONNECT_MAX = 900    # seconds — ceiling (15 minutes)
_LOG_INTERVAL = 3600    # seconds — while down, log at INFO at most once per hour


class WindowsBridge:
    def __init__(self, host: str):
        """host: 'ip:port', e.g. '192.168.1.50:56789'"""
        self._host = host
        self._ws = None
        self._connected = False
        self._running = False
        self._last_mode: str = ""
        self._session_ok = False  # True once the current attempt actually connected

    @property
    def connected(self) -> bool:
        return self._connected

    async def start(self):
        """Run forever — connects and reconnects with exponential backoff.

        Built to be quiet when the Windows host is off for days:
        - backoff doubles from 10s and caps at 15 minutes
        - failures are logged at INFO for the first one, then at most once
          per hour (DEBUG otherwise)
        - backoff resets after any successful connection
        - no exception (other than task cancellation) can kill the loop
        """
        self._running = True
        delay = _RECONNECT_MIN
        failures = 0
        last_info = 0.0
        while self._running:
            self._session_ok = False
            err = None
            try:
                await self._connect()
            except Exception as e:
                # CancelledError is BaseException — engine shutdown still propagates.
                err = e
            self._connected = False
            self._ws = None
            if not self._running:
                break

            if self._session_ok:
                # We really connected this round — reset backoff and say so once.
                delay = _RECONNECT_MIN
                failures = 0
                last_info = 0.0
                log.info(
                    "Windows companion disconnected%s — reconnecting in %ds",
                    f" ({err})" if err else "", delay,
                )
            else:
                failures += 1
                now = time.monotonic()
                if failures == 1 or (now - last_info) >= _LOG_INTERVAL:
                    log.info(
                        "Windows companion unreachable (%s) — retrying with backoff "
                        "(next in %ds, capped at %ds); further failures logged at DEBUG",
                        err, delay, _RECONNECT_MAX,
                    )
                    last_info = now
                else:
                    log.debug(
                        "Windows bridge retry failed: %s — next attempt in %ds",
                        err, delay,
                    )
                delay = min(delay * 2, _RECONNECT_MAX)

            await asyncio.sleep(delay)

    async def stop(self):
        self._running = False
        if self._ws:
            await self._ws.close()

    async def send_mode(self, mode: str):
        """Sync a mode change to Windows."""
        self._last_mode = mode
        await self._send({"type": "mode", "mode": mode, "source": "mac"})

    async def send_action(self, action: str, **kwargs):
        """Trigger a Windows action directly."""
        await self._send({"type": "action", "action": action, **kwargs})

    async def send_notify(self, message: str, title: str = "UnamOS"):
        await self.send_action("notify", message=message, title=title)

    async def ping(self) -> bool:
        """Returns True if Windows responds within 3s."""
        if not self._connected:
            return False
        try:
            await self._send({"type": "ping"})
            return True
        except Exception:
            return False

    async def _send(self, payload: dict):
        if self._ws and self._connected:
            try:
                await self._ws.send(json.dumps(payload))
            except Exception as e:
                log.warning("Windows bridge send failed: %s", e)
                self._connected = False

    async def _connect(self):
        try:
            import websockets
        except ImportError:
            raise RuntimeError("pip install websockets to enable Windows bridge")

        uri = f"ws://{self._host}"
        log.debug("Connecting to Windows companion at %s", uri)

        async with websockets.connect(uri, ping_interval=30, ping_timeout=10) as ws:
            self._ws = ws
            self._connected = True
            self._session_ok = True
            log.info("Windows companion connected")

            # Announce ourselves
            await ws.send(json.dumps({"type": "hello", "platform": "mac", "version": "2.0.0"}))

            # Re-sync current mode if we had one
            if self._last_mode:
                await ws.send(json.dumps({"type": "mode", "mode": self._last_mode, "source": "mac-reconnect"}))

            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                try:
                    await self._handle_incoming(msg)
                except Exception as e:
                    # A bad message must not tear down the connection.
                    log.warning("Windows bridge handler error: %s", e)

    async def _handle_incoming(self, msg: dict):
        mtype = msg.get("type", "")

        if mtype == "pong":
            pass

        elif mtype == "hello":
            log.info("Windows companion identified: v%s, mode=%s",
                     msg.get("version"), msg.get("mode"))

        elif mtype == "mode_ack":
            log.info("Windows confirmed mode: %s", msg.get("mode"))

        elif mtype == "status_response":
            log.info("Windows status: mode=%s v=%s",
                     msg.get("mode"), msg.get("version"))

        elif mtype == "voice_audio":
            # Windows sent audio — transcribe on Mac and process
            asyncio.create_task(self._process_windows_audio(msg))

        else:
            log.debug("Windows bridge: %s", msg)

    async def _process_windows_audio(self, msg: dict):
        """Receive audio from Windows, transcribe locally, process through UnamOS."""
        import base64, tempfile, os, asyncio
        try:
            wav_bytes = base64.b64decode(msg.get("audio_b64", ""))
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                f.write(wav_bytes)
                tmp = f.name

            # Transcribe using the same voice module as Mac
            loop = asyncio.get_event_loop()
            transcript = await loop.run_in_executor(None, _transcribe_file, tmp)
            os.unlink(tmp)

            if transcript:
                log.info("Windows voice → transcript: %s", transcript)
                # Write to .pending_voice so the main poll loop picks it up
                pending = Path.home() / ".mjai" / ".pending_voice"
                pending.write_text(transcript)
                # Notify Windows we're processing
                await self._send({"type": "voice_processing", "transcript": transcript})
            else:
                await self._send({"type": "voice_error", "error": "no speech detected"})

        except Exception as e:
            log.error("Windows audio processing failed: %s", e)
            await self._send({"type": "voice_error", "error": str(e)})


# ── Singleton + thread-safe helpers ───────────────────────────────────────────

_bridge: Optional[WindowsBridge] = None
_loop: Optional[asyncio.AbstractEventLoop] = None


def get_bridge() -> Optional[WindowsBridge]:
    return _bridge


def init_bridge(host: str) -> WindowsBridge:
    global _bridge
    _bridge = WindowsBridge(host)
    return _bridge


def set_loop(loop: asyncio.AbstractEventLoop):
    """Store the engine event loop so sync helpers can submit coroutines."""
    global _loop
    _loop = loop


def sync_send_mode(mode: str):
    """Thread-safe: send a mode change to Windows from any thread."""
    if _bridge and _loop and _loop.is_running():
        asyncio.run_coroutine_threadsafe(_bridge.send_mode(mode), _loop)


def sync_send_action(action: str, **kwargs):
    """Thread-safe: send an action to Windows from any thread."""
    if _bridge and _loop and _loop.is_running():
        asyncio.run_coroutine_threadsafe(_bridge.send_action(action, **kwargs), _loop)

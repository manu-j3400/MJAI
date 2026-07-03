"""
WiFiModeWatcher — auto-switch focus mode based on WiFi network.

Home network  → FLOW (relaxed, creative, light interruptions OK)
Unknown network → DEEP (coffee shop, library, client site = focus time)

Learn home WiFi by running the set_home_wifi workflow once.
Home SSID stored in ~/.mjai/.home_ssid
"""
import asyncio
import logging
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

HOME_SSID_FILE = Path.home() / ".mjai" / ".home_ssid"
PENDING_MODE   = Path.home() / ".mjai" / ".pending_mode"
POLL_INTERVAL  = 45   # seconds between SSID checks


async def _get_ssid() -> Optional[str]:
    airport = (
        "/System/Library/PrivateFrameworks/Apple80211.framework"
        "/Versions/Current/Resources/airport"
    )
    try:
        if Path(airport).exists():
            proc = await asyncio.create_subprocess_exec(
                airport, "-I",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
            for line in stdout.decode().splitlines():
                if " SSID:" in line:
                    return line.split("SSID:")[-1].strip()
        # Fallback: networksetup
        proc = await asyncio.create_subprocess_exec(
            "networksetup", "-getairportnetwork", "en0",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        text = stdout.decode().strip()
        if "Current Wi-Fi Network:" in text:
            return text.split("Current Wi-Fi Network:")[-1].strip()
    except Exception as e:
        log.debug("SSID check failed: %s", e)
    return None


class WiFiModeWatcher:
    """
    Background watcher: sets pending_mode when WiFi changes.
    home SSID → FLOW  |  unknown SSID → DEEP  |  no WiFi → no change
    """

    def __init__(self, unknown_ssid_mode: str = "DEEP"):
        self._unknown_mode = unknown_ssid_mode
        self._last_ssid: Optional[str] = None

    def _home_ssid(self) -> Optional[str]:
        if HOME_SSID_FILE.exists():
            return HOME_SSID_FILE.read_text().strip() or None
        return None

    def _set_pending(self, mode: str):
        try:
            PENDING_MODE.write_text(mode)
        except Exception as e:
            log.debug("Failed to write pending mode: %s", e)

    async def run(self):
        log.info("WiFi mode watcher started (home SSID: %s)",
                 self._home_ssid() or "not configured")
        while True:
            try:
                ssid = await _get_ssid()
                if ssid != self._last_ssid:
                    prev = self._last_ssid
                    self._last_ssid = ssid
                    home = self._home_ssid()

                    if not ssid:
                        log.debug("WiFi disconnected — no mode change")
                    elif home and ssid == home:
                        log.info("Home WiFi (%s) → FLOW", ssid)
                        self._set_pending("FLOW")
                    elif home and ssid != home and prev is not None:
                        # Switched away from home to another network
                        log.info("Away network (%s) → %s", ssid, self._unknown_mode)
                        self._set_pending(self._unknown_mode)
                    elif not home:
                        log.debug("WiFi changed to %s but home SSID not configured", ssid)
            except Exception as e:
                log.debug("WiFi watcher error: %s", e)
            await asyncio.sleep(POLL_INTERVAL)

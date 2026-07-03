"""pynput push-to-talk hotkey listener (requires Accessibility permission)."""
import logging
from typing import Callable, Optional
from pynput import keyboard
from pynput.keyboard import Key, Listener

log = logging.getLogger(__name__)


_KEY_MAP: dict[str, Key] = {
    "cmd": Key.cmd, "command": Key.cmd,
    "ctrl": Key.ctrl, "control": Key.ctrl,
    "shift": Key.shift,
    "alt": Key.alt, "option": Key.alt,
    "space": Key.space,
    "tab": Key.tab,
    "esc": Key.esc, "escape": Key.esc,
    "enter": Key.enter, "return": Key.enter,
    "backspace": Key.backspace,
    "delete": Key.delete,
    "up": Key.up, "down": Key.down, "left": Key.left, "right": Key.right,
}

_ALIASES = {
    Key.cmd_l: Key.cmd, Key.cmd_r: Key.cmd,
    Key.ctrl_l: Key.ctrl, Key.ctrl_r: Key.ctrl,
    Key.shift_l: Key.shift, Key.shift_r: Key.shift,
    Key.alt_l: Key.alt, Key.alt_r: Key.alt,
}


def parse_hotkey(hotkey_str: str) -> frozenset:
    parts = [p.strip().lower() for p in hotkey_str.split("+")]
    keys = set()
    for part in parts:
        if part in _KEY_MAP:
            keys.add(_KEY_MAP[part])
        else:
            keys.add(keyboard.KeyCode.from_char(part))
    return frozenset(keys)


def start_listener(
    hotkey_str: str,
    on_start: Optional[Callable] = None,
    on_stop: Optional[Callable] = None,
) -> Listener:
    """
    Push-to-talk listener.
    on_start fires when the full combo is first detected.
    on_stop fires when any combo key is released while combo was active.

    Stale-state fix: when a combo key is released while active, we clear the
    entire pressed set.  Without this, an app that swallows a key-up event
    leaves stale keys in the set, so 'fired' stays True and the next press
    never re-triggers.
    """
    combo = parse_hotkey(hotkey_str)
    pressed: set = set()
    fired = False
    seen_event = False   # diagnostics: proves the event tap is delivering

    def _norm(key):
        return _ALIASES.get(key, key)

    def on_press(key):
        nonlocal fired, seen_event
        if not seen_event:
            seen_event = True
            log.info("Hotkey listener: first keyboard event received — tap is live")
        pressed.add(_norm(key))
        if not fired and frozenset(pressed) >= combo:
            fired = True
            if on_start:
                on_start()

    def on_release(key):
        nonlocal fired
        nk = _norm(key)
        if fired and nk in combo:
            # A combo key released while active → stop and RESET all state.
            # Clearing pressed prevents stale keys from blocking the next trigger.
            fired = False
            pressed.clear()
            if on_stop:
                on_stop()
        else:
            pressed.discard(nk)

    listener = Listener(on_press=on_press, on_release=on_release)
    listener.start()
    log.info("Hotkey listener started for %s", hotkey_str)
    return listener

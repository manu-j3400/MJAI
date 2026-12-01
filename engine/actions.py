"""
UnamOS Workflow Action Handlers
Each action takes a step dict + context dict and returns an output dict.
"""
import asyncio
import httpx
import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

OLLAMA_BASE = "http://localhost:11434"
MJAI_DIR = Path.home() / ".mjai"
ACTIONS_DIR = MJAI_DIR / "actions"


def _render(text: str, ctx: dict) -> str:
    """Simple {{variable}} template substitution."""
    for k, v in ctx.items():
        text = text.replace(f"{{{{{k}}}}}", str(v))
    return text


async def run_action(step: dict, ctx: dict) -> dict:
    """Dispatch to the right action handler. Returns output dict merged into ctx."""
    action_type = step.get("action", "shell")
    try:
        if action_type == "notify":
            return await _notify(step, ctx)
        elif action_type == "shell":
            return await _shell(step, ctx)
        elif action_type == "http":
            return await _http(step, ctx)
        elif action_type == "ollama":
            return await _ollama(step, ctx)
        elif action_type == "claude":
            return await _claude(step, ctx)
        elif action_type == "set_mode":
            return await _set_mode(step, ctx)
        elif action_type == "open_app":
            return await _open_app(step, ctx)
        elif action_type == "set_volume":
            return await _set_volume(step, ctx)
        elif action_type == "close_app":
            return await _close_app(step, ctx)
        elif action_type == "memory_set":
            return await _memory_set(step, ctx)
        elif action_type == "memory_get":
            return await _memory_get(step, ctx)
        elif action_type == "memory_append":
            return await _memory_append(step, ctx)
        elif action_type == "speak":
            return await _speak(step, ctx)
        elif action_type == "wait":
            await asyncio.sleep(float(step.get("seconds", 1)))
            return {}
        elif action_type == "open_url":
            return await _open_url(step, ctx)
        elif action_type == "send_imessage":
            return await _send_imessage(step, ctx)
        elif action_type == "windows":
            return await _windows(step, ctx)
        elif action_type == "transform_clipboard":
            return await _transform_clipboard(step, ctx)
        elif action_type == "read_clipboard":
            return await _read_clipboard(step, ctx)
        elif action_type == "layout_windows":
            return await _layout_windows(step, ctx)
        elif action_type == "scrape_ideas":
            return await _scrape_ideas(step, ctx)
        elif action_type == "fetch_web":
            return await _fetch_web(step, ctx)
        elif action_type == "read_imessages":
            return await _read_imessages(step, ctx)
        elif action_type == "activity_summary":
            return await _activity_summary(step, ctx)
        elif action_type == "build_profile_corpus":
            return await _build_profile_corpus(step, ctx)
        elif action_type == "load_profile":
            return await _load_profile(step, ctx)
        elif action_type == "save_profile":
            return await _save_profile(step, ctx)
        else:
            log.warning("Unknown action type: %s", action_type)
            return {"error": f"unknown action: {action_type}"}
    except Exception as e:
        log.error("Action %s failed: %s", action_type, e)
        return {"error": str(e)}


async def _notify(step: dict, ctx: dict) -> dict:
    msg = _render(step.get("message", ""), ctx)
    title = _render(step.get("title", "UnamOS"), ctx)
    # osascript `display notification` is silently dropped by macOS for this
    # app (never registered in Notification Center). Deliver through the
    # menubar's main-thread poll instead: overlay pill + app notification.
    text = f"{title}  —  {msg}" if title and title != "UnamOS" else msg
    try:
        with open(MJAI_DIR / ".pending_overlay", "a") as f:
            f.write(text[:300].replace("\n", " ") + "\n")
    except Exception as e:
        log.warning("notify delivery failed: %s", e)
    log.info("notify: %s", msg)
    return {"notified": msg}


async def _shell(step: dict, ctx: dict) -> dict:
    import shutil
    script = step.get("script") or step.get("command", "")
    args = [_render(str(a), ctx) for a in step.get("args", [])]

    if script:
        # Prefer custom script in ACTIONS_DIR; fall back to system PATH
        custom = ACTIONS_DIR / script
        if custom.exists():
            cmd = [str(custom)] + args
        else:
            resolved = shutil.which(script) or script
            cmd = [resolved] + args
    else:
        cmd = args

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(Path.home()),
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
    output = stdout.decode().strip()
    output_key = step.get("output_key", step.get("id", "shell_output"))
    log.info("shell %s → %s", cmd[0], output[:80])
    return {output_key: output, f"{output_key}_exit": proc.returncode}


async def _activity_summary(step: dict, ctx: dict) -> dict:
    """Compact stats of the day's tracked activity (apps, sites, searches)."""
    from engine.activity_tracker import summarize_day
    day = _render(str(step.get("day", "")), ctx) or None
    loop = asyncio.get_event_loop()
    text = await loop.run_in_executor(None, summarize_day, day)
    output_key = step.get("output_key", step.get("id", "activity"))
    log.info("activity_summary: %d chars", len(text))
    return {output_key: text}


async def _build_profile_corpus(step: dict, ctx: dict) -> dict:
    """Scan local Claude history → digest of the user's prose/arxiv/projects.
    Also flags whether the corpus changed since the last profile build."""
    from engine import profile_builder as pb
    loop = asyncio.get_event_loop()
    corpus = await loop.run_in_executor(None, pb.gather_corpus)
    digest = pb.corpus_digest(corpus)
    stale = pb.is_stale(corpus)
    # Stash the corpus hash so save_profile can mark it fresh
    ctx["_profile_corpus"] = corpus
    key = step.get("output_key", step.get("id", "corpus"))
    log.info("profile corpus: %d msgs, %d arxiv, stale=%s",
             len(corpus["messages"]), len(corpus["arxiv"]), stale)
    return {key: digest, f"{key}_stale": "yes" if stale else "no"}


async def _load_profile(step: dict, ctx: dict) -> dict:
    from engine import profile_builder as pb
    key = step.get("output_key", step.get("id", "profile"))
    text = pb.load_profile() or "No profile built yet."
    return {key: text}


async def _save_profile(step: dict, ctx: dict) -> dict:
    from engine import profile_builder as pb
    text = _render(str(step.get("text", "")), ctx).strip()
    corpus = ctx.get("_profile_corpus")
    if text and corpus:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, pb.save_profile, text, corpus)
        return {"profile_saved": True}
    return {"profile_saved": False}


async def _http(step: dict, ctx: dict) -> dict:
    url = _render(step.get("url", ""), ctx)
    method = step.get("method", "GET").upper()
    headers = step.get("headers", {})
    body = step.get("body")
    if body and isinstance(body, str):
        body = _render(body, ctx)

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.request(method, url, headers=headers, content=body)
        resp.raise_for_status()
        try:
            data = resp.json()
        except Exception:
            data = resp.text

    output_key = step.get("output_key", step.get("id", "http_response"))
    log.info("http %s %s → %d", method, url, resp.status_code)
    return {output_key: data}


async def _ollama(step: dict, ctx: dict) -> dict:
    """Run a prompt through local Ollama. Returns the text response."""
    model = step.get("model", "dolphin3:8b")
    prompt = _render(step.get("prompt", ""), ctx)
    system = _render(step.get("system", ""), ctx)

    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
    }
    if system:
        payload["system"] = system

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(f"{OLLAMA_BASE}/api/generate", json=payload)
        resp.raise_for_status()
        data = resp.json()

    text = data.get("response", "").strip()
    output_key = step.get("output_key", step.get("id", "ollama_response"))
    log.info("ollama %s → %s...", model, text[:60])
    return {output_key: text}


async def _claude(step: dict, ctx: dict) -> dict:
    """Run a prompt through Claude CLI (claude -p)."""
    prompt = _render(step.get("prompt", ""), ctx)
    claude_bin = subprocess.run(
        ["which", "claude"], capture_output=True, text=True
    ).stdout.strip() or "/Users/manujawahar/.local/bin/claude"

    # Match the env the working background calls use: disable desktop and clear
    # CLAUDECODE so the CLI never thinks it's nested and refuses to launch.
    env = dict(os.environ)
    env["CLAUDE_DISABLE_DESKTOP"] = "1"
    env.pop("CLAUDECODE", None)

    # Heavy workflows (brainstorm, research) send big prompts and Opus can take
    # 60-120s to answer — the old 60s cap timed them out mid-generation.
    timeout = float(step.get("timeout", 180))

    proc = await asyncio.create_subprocess_exec(
        claude_bin, "-p", prompt,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd="/tmp",
        env=env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        log.error("claude action timed out after %.0fs", timeout)
        raise RuntimeError(f"claude timed out after {int(timeout)}s")
    text = stdout.decode().strip()
    lowered = text.lower()
    if not text or "not logged in" in lowered or "please run /login" in lowered:
        err = stderr.decode().strip()[:160] if stderr else ""
        log.error("claude action failed: out=%r err=%r", text[:120] or "(empty)", err)
        raise RuntimeError(f"claude CLI failed: {text[:120] or err or 'empty output'}")
    output_key = step.get("output_key", step.get("id", "claude_response"))
    log.info("claude → %s...", text[:60])
    return {output_key: text}


async def _set_mode(step: dict, ctx: dict) -> dict:
    """Post a mode-change signal to the running MJAI daemon via state file."""
    mode = _render(step.get("mode", ""), ctx)
    state_path = MJAI_DIR / ".pending_mode"
    state_path.write_text(mode)
    log.info("set_mode → %s (pending)", mode)
    return {"mode_set": mode}


async def _open_app(step: dict, ctx: dict) -> dict:
    app = _render(step.get("app", step.get("args", [""])[0] if step.get("args") else ""), ctx)
    force_new = bool(step.get("new") or step.get("force_new"))

    if not force_new:
        # If the app is already running, just activate it (bring existing
        # windows forward) instead of launching — no duplicate windows.
        check = await asyncio.create_subprocess_exec(
            "osascript", "-e", f'application "{app}" is running',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await check.communicate()
        if out.decode().strip() == "true":
            proc = await asyncio.create_subprocess_exec(
                "osascript", "-e", f'tell application "{app}" to activate',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
            return {"opened": app, "activated": True}

    cmd = ["open", "-na", app] if force_new else ["open", "-a", app]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await proc.wait()
    return {"opened": app, "new_window": force_new}


async def _set_volume(step: dict, ctx: dict) -> dict:
    level = _render(str(step.get("level", step.get("args", [50])[0])), ctx)
    proc = await asyncio.create_subprocess_exec(
        "osascript", "-e", f"set volume output volume {level}",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await proc.wait()
    return {"volume": int(level)}


async def _close_app(step: dict, ctx: dict) -> dict:
    app = _render(step.get("app", ""), ctx)
    proc = await asyncio.create_subprocess_exec(
        "osascript", "-e", f'tell application "{app}" to quit',
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await proc.wait()
    return {"closed": app}


async def _memory_set(step: dict, ctx: dict) -> dict:
    from engine.memory import get_store
    key = _render(step.get("key", ""), ctx)
    value = _render(str(step.get("value", "")), ctx)
    await get_store().set(key, value)
    log.info("memory_set: %s = %s", key, value[:50] if isinstance(value, str) else value)
    return {f"memory.{key}": value}


async def _memory_get(step: dict, ctx: dict) -> dict:
    from engine.memory import get_store
    key = _render(step.get("key", ""), ctx)
    default = step.get("default", "")
    value = await get_store().get(key, default)
    output_key = step.get("output_key", f"memory.{key}")
    log.info("memory_get: %s = %s", key, str(value)[:50])
    return {output_key: value}


async def _memory_append(step: dict, ctx: dict) -> dict:
    from engine.memory import get_store
    key = _render(step.get("key", ""), ctx)
    value = _render(str(step.get("value", "")), ctx).strip()
    # Never store empty/blank entries — an empty extraction (e.g. a "none"
    # pattern day) would otherwise pollute the list with "" items.
    if not value:
        log.info("memory_append: skipped empty value for %s", key)
        return {f"memory.{key}_appended": ""}
    max_len = int(step.get("max_len", 100))
    await get_store().append(key, value, max_len)
    return {f"memory.{key}_appended": value}


async def _speak(step: dict, ctx: dict) -> dict:
    """macOS text-to-speech via say command.

    Muted globally when ~/.mjai/.tts_off exists — text goes to the overlay
    pill instead of the speakers. Delete that file to re-enable voice.
    """
    text = _render(step.get("text", step.get("message", "")), ctx)
    if (MJAI_DIR / ".tts_off").exists():
        try:
            with open(MJAI_DIR / ".pending_overlay", "a") as f:
                f.write(text[:200].replace("\n", " ") + "\n")
        except Exception:
            pass
        log.info("speak (muted → overlay): %s", text[:60])
        return {"spoken": text, "muted": True}
    voice = step.get("voice", "Samantha")
    rate = step.get("rate", 175)
    proc = await asyncio.create_subprocess_exec(
        "say", "-v", voice, "-r", str(rate), text,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await proc.wait()
    log.info("speak: %s", text[:60])
    return {"spoken": text}


async def _open_url(step: dict, ctx: dict) -> dict:
    url = _render(step.get("url", ""), ctx)
    proc = await asyncio.create_subprocess_exec(
        "open", url,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await proc.wait()
    log.info("open_url: %s", url)
    return {"opened_url": url}


async def _send_imessage(step: dict, ctx: dict) -> dict:
    to  = _render(step.get("to", ""), ctx)
    msg = _render(step.get("message", ""), ctx)
    escaped = msg.replace('"', '\\"')
    script = f'''
    tell application "Messages"
        set theService to 1st service whose service type = iMessage
        set theBuddy to buddy "{to}" of theService
        send "{escaped}" to theBuddy
    end tell
    '''
    proc = await asyncio.create_subprocess_exec(
        "osascript", "-e", script,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await proc.wait()
    log.info("send_imessage: to=%s", to)
    return {"imessage_sent": to}


async def _transform_clipboard(step: dict, ctx: dict) -> dict:
    """Transform clipboard content with Claude. instruction can use {{variables}}."""
    instruction = _render(step.get("instruction", "Improve this text"), ctx)
    output_key  = step.get("output_key", step.get("id", "transformed"))
    loop = asyncio.get_event_loop()
    from engine.clipboard_ai import transform_clipboard
    result = await loop.run_in_executor(None, transform_clipboard, instruction)
    log.info("transform_clipboard → %d chars", len(result))
    return {output_key: result, "clipboard_transformed": True}


async def _read_clipboard(step: dict, ctx: dict) -> dict:
    """Read current clipboard into context."""
    output_key = step.get("output_key", step.get("id", "clipboard"))
    from engine.clipboard_ai import get_clipboard
    text = get_clipboard()
    log.info("read_clipboard: %d chars", len(text))
    return {output_key: text}


async def _layout_windows(step: dict, ctx: dict) -> dict:
    """Apply a window layout: list of {app, x, y, w, h} entries."""
    layout = step.get("layout", [])
    loop = asyncio.get_event_loop()
    from engine.app_enforcer import _layout_window
    for entry in layout:
        app = _render(entry.get("app", ""), ctx)
        x   = int(entry.get("x", 0))
        y   = int(entry.get("y", 25))
        w   = int(entry.get("w", 900))
        h   = int(entry.get("h", 600))
        if app:
            await loop.run_in_executor(None, _layout_window, app, x, y, w, h)
    log.info("layout_windows: applied %d rules", len(layout))
    return {"layout_applied": len(layout)}


async def _read_imessages(step: dict, ctx: dict) -> dict:
    """
    Read recent iMessages from Messages.app via AppleScript.
    Returns unread messages from the last N hours, grouped by sender.
    """
    hours = int(step.get("hours", 8))
    limit = int(step.get("limit", 30))
    output_key = step.get("output_key", step.get("id", "messages"))

    script = f"""
    set resultText to ""
    tell application "Messages"
        set allChats to every chat
        set msgCount to 0
        repeat with aChat in allChats
            try
                set msgs to (messages of aChat whose date received > (current date) - {hours * 3600})
                repeat with aMsg in msgs
                    if msgCount < {limit} then
                        set senderName to ""
                        try
                            set senderName to handle of sender of aMsg
                        end try
                        set msgText to text of aMsg
                        set resultText to resultText & senderName & ": " & msgText & "\n"
                        set msgCount to msgCount + 1
                    end if
                end repeat
            end try
        end repeat
    end tell
    return resultText
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript", "-e", script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
        text = stdout.decode().strip()
        if not text and stderr:
            text = f"[iMessage read error: {stderr.decode().strip()[:100]}]"
        log.info("read_imessages: %d chars", len(text))
        return {output_key: text or "(no messages)"}
    except asyncio.TimeoutError:
        log.warning("read_imessages timed out")
        return {output_key: "(timed out reading messages)"}
    except Exception as e:
        log.warning("read_imessages error: %s", e)
        return {output_key: f"(error: {e})"}


async def _scrape_ideas(step: dict, ctx: dict) -> dict:
    """Scrape HN, GitHub, Reddit, Product Hunt and return formatted text."""
    focus = _render(step.get("focus", "developer tools and macOS automation"), ctx)
    output_key = step.get("output_key", step.get("id", "scraped_ideas"))
    loop = asyncio.get_event_loop()
    from engine.idea_scraper import scrape_all
    result = await loop.run_in_executor(None, scrape_all, focus)
    log.info("scrape_ideas: %d chars from web", len(result))
    return {output_key: result}


async def _fetch_web(step: dict, ctx: dict) -> dict:
    """Fetch a URL and return plain text (strips HTML tags)."""
    url = _render(step.get("url", ""), ctx)
    output_key = step.get("output_key", step.get("id", "web_content"))
    if not url:
        return {output_key: ""}
    loop = asyncio.get_event_loop()
    import urllib.request
    headers = {"User-Agent": "Mozilla/5.0 UnamOS/2.0"}

    def _do_fetch():
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read().decode("utf-8", errors="replace")
            # Strip HTML tags
            import re
            text = re.sub(r'<[^>]+>', ' ', body)
            text = re.sub(r'\s+', ' ', text).strip()
            return text[:4000]
        except Exception as e:
            log.debug("fetch_web %s: %s", url, e)
            return f"Failed to fetch {url}: {e}"

    result = await loop.run_in_executor(None, _do_fetch)
    log.info("fetch_web: %s → %d chars", url, len(result))
    return {output_key: result}


async def _windows(step: dict, ctx: dict) -> dict:
    """Forward an action to the Windows companion via the bridge."""
    from windows_bridge import get_bridge
    bridge = get_bridge()
    if bridge is None or not bridge.connected:
        log.warning("windows action: bridge not connected")
        return {"windows_error": "not connected"}

    action = step.get("windows_action", "notify")
    payload = {k: _render(str(v), ctx) for k, v in step.items()
               if k not in ("action", "id", "windows_action")}
    payload["action"] = action
    await bridge.send_action(action, **{k: v for k, v in payload.items() if k != "action"})
    log.info("windows action forwarded: %s", action)
    return {"windows_sent": action}

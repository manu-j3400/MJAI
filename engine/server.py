"""
UnamOS Engine Server
FastAPI app + background services inside MJAI.app:
  - Cron scheduler (APScheduler)
  - Background triggers: app events, battery, network, iMessage, file watcher
  - MongoDB memory store
  - /webhook/<path>   — trigger workflows via HTTP
  - /api/workflows    — list workflows
  - /api/runs         — recent run history
  - /api/status       — system status
  - /api/memory       — persistent memory store
  - /                 — web dashboard
"""
import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from engine.workflow import WorkflowEngine

log = logging.getLogger(__name__)

DASHBOARD_DIR = Path(__file__).parent.parent / "dashboard"

app = FastAPI(title="UnamOS Engine", version="2.0.0", docs_url=None)

# Serve dashboard at /
@app.get("/")
async def dashboard_root():
    return FileResponse(DASHBOARD_DIR / "index.html")

_engine: Optional[WorkflowEngine] = None
_config = None   # set from menubar after config loads

# Calendar event callbacks — menubar.py sets these to wire UI reactions
_calendar_hooks: dict[str, Any] = {
    "on_soon":  None,   # fn(event_dict)
    "on_start": None,   # fn(event_dict)
    "on_end":   None,   # fn(event_dict)
}


def set_engine(engine: WorkflowEngine):
    global _engine
    _engine = engine


def set_config(config):
    global _config
    _config = config


def set_calendar_hooks(on_soon=None, on_start=None, on_end=None):
    """Called by menubar.py to wire overlay/mode-switch reactions."""
    _calendar_hooks["on_soon"]  = on_soon
    _calendar_hooks["on_start"] = on_start
    _calendar_hooks["on_end"]   = on_end


def _on_meeting_soon(event: dict):
    log.info("Meeting soon callback: %s", event["title"])
    if _calendar_hooks["on_soon"]:
        _calendar_hooks["on_soon"](event)


def _on_meeting_start(event: dict):
    log.info("Meeting start callback: %s", event["title"])
    if _calendar_hooks["on_start"]:
        _calendar_hooks["on_start"](event)


def _on_meeting_end(event: dict):
    log.info("Meeting end callback: %s", event["title"])
    if _calendar_hooks["on_end"]:
        _calendar_hooks["on_end"](event)


@app.on_event("startup")
async def _startup():
    """Boot all background services when uvicorn starts."""
    if _engine is None:
        return

    # 1. MongoDB memory store
    from engine.memory import get_store
    store = get_store()
    connected = await store.connect()
    _engine._memory = store

    # Wire MongoDB for run history too
    if connected:
        from motor.motor_asyncio import AsyncIOMotorClient
        client = AsyncIOMotorClient("mongodb://localhost:27017", serverSelectionTimeoutMS=2000)
        _engine._db = client["unamosvos"]

    # 2. Cron scheduler — wire back to engine so reload() propagates
    from engine.scheduler import WorkflowScheduler
    scheduler = WorkflowScheduler(_engine)
    scheduler.start()
    _engine._scheduler = scheduler

    # 3. Background triggers
    asyncio.create_task(_start_triggers())

    # 4. Windows bridge (if configured)
    if _config and _config.windows_host:
        from windows_bridge import init_bridge, set_loop
        bridge = init_bridge(_config.windows_host)
        set_loop(asyncio.get_event_loop())
        asyncio.create_task(bridge.start())
        log.info("Windows bridge starting → %s", _config.windows_host)

    # 5. App enforcer — hide distracting apps in focus modes
    from engine.app_enforcer import AppEnforcer
    _engine._enforcer = AppEnforcer()
    asyncio.create_task(_engine._enforcer.run())
    log.info("App enforcer started.")

    # 5b. Clipboard watcher — keep clipboard context fresh + ConceptLinker
    import re as _re
    import shutil as _shutil
    import subprocess as _subprocess
    import threading as _threading

    from engine.clipboard_ai import ClipboardWatcher

    _concept_cooldown: dict = {}   # term → last_fire_time

    def _is_technical_term(text: str) -> bool:
        """Returns True if clipboard looks like a single technical term worth defining."""
        t = text.strip()
        if len(t) < 3 or len(t) > 60:
            return False
        if '\n' in t or len(t.split()) > 5:
            return False
        # Looks like a code identifier, acronym, or technical phrase
        return bool(_re.match(r'^[A-Za-z][A-Za-z0-9_\-\.]+$', t) or
                    _re.match(r'^[A-Z]{2,}$', t) or          # acronym
                    t.replace(' ', '').isalpha())              # short phrase

    def _concept_linker(term: str):
        """Background thread: define a technical term and notify."""
        import time, os
        last = _concept_cooldown.get(term.lower(), 0)
        if time.time() - last < 300:   # 5-min cooldown per term
            return
        _concept_cooldown[term.lower()] = time.time()

        claude_bin = _shutil.which("claude") or str(Path.home() / ".local/bin/claude")
        # Read existing memory context to link concepts
        mem_path = Path.home() / ".mjai" / ".memory_context"
        memory_hint = mem_path.read_text().strip()[:200] if mem_path.exists() else ""

        prompt = f"""Define this technical term in 1-2 sentences for an experienced developer.
Term: {term}
Developer context (what they know): {memory_hint or "Python, macOS, AI/ML, FastAPI"}
If it's a common word or not technical, reply with just: SKIP
Format: "[Term] is [plain definition]. [Optional: link to a concept they likely know.]"
Max 30 words."""

        try:
            env = dict(os.environ)
            env["CLAUDE_DISABLE_DESKTOP"] = "1"
            r = _subprocess.run(
                [claude_bin, "-p", prompt],
                capture_output=True, text=True, timeout=20,
                cwd="/tmp", env=env,
            )
            definition = r.stdout.strip()
            if definition and "SKIP" not in definition:
                try:
                    Path.home().joinpath(".mjai", ".pending_overlay").write_text(
                        f"gray|{term}  ·  {definition[:120]}"
                    )
                except Exception:
                    pass
                log.info("ConceptLinker: %s → %s", term, definition[:60])
        except Exception as e:
            log.debug("ConceptLinker error: %s", e)

    def _on_clip_change(text: str):
        # Write to fast-path file for context gathering
        try:
            _clip_path = Path.home() / ".mjai" / ".clipboard_cache"
            _clip_path.write_text(text[:500])
        except Exception:
            pass
        # ConceptLinker: define technical terms silently
        try:
            if _is_technical_term(text):
                _threading.Thread(
                    target=_concept_linker, args=(text.strip(),), daemon=True
                ).start()
        except Exception:
            pass

    _engine._clipboard_watcher = ClipboardWatcher(on_change=_on_clip_change)
    asyncio.create_task(_engine._clipboard_watcher.run())
    log.info("Clipboard watcher + ConceptLinker started.")

    # 6. Calendar watcher — auto-prep for meetings
    from engine.calendar_watcher import CalendarWatcher
    _engine._calendar = CalendarWatcher(
        on_meeting_soon=_on_meeting_soon,
        on_meeting_start=_on_meeting_start,
        on_meeting_end=_on_meeting_end,
    )
    asyncio.create_task(_engine._calendar.run())
    log.info("Calendar watcher started.")

    # 7. Posture monitor — break reminder after 90min focus
    from engine.posture import PostureMonitor
    _engine._posture = PostureMonitor()
    asyncio.create_task(_engine._posture.run())
    log.info("Posture monitor started.")

    # 8. ThinkPause — pre-fetch Claude answer when user pauses coding
    from engine.think_pause import ThinkPauseWatcher
    _engine._think_pause = ThinkPauseWatcher()
    asyncio.create_task(_engine._think_pause.run())
    log.info("ThinkPause watcher started.")

    # 9. WiFi mode watcher — home SSID → FLOW, away → DEEP
    from engine.wifi_mode import WiFiModeWatcher
    _engine._wifi_watcher = WiFiModeWatcher(unknown_ssid_mode="DEEP")
    asyncio.create_task(_engine._wifi_watcher.run())
    log.info("WiFi mode watcher started.")

    # 10. Activity tracker — local-only log of apps/sites/searches for
    # pattern learning (day_review workflow mines it nightly)
    from engine.activity_tracker import ActivityTracker
    _engine._activity = ActivityTracker()
    asyncio.create_task(_engine._activity.run())
    log.info("Activity tracker started.")

    # 11. Proactive nudger — learned patterns + live behavior → rare, timely nudges
    from engine.proactive import ProactiveNudger
    _engine._proactive = ProactiveNudger()
    asyncio.create_task(_engine._proactive.run())
    log.info("Proactive nudger started.")

    log.info("UnamOS engine fully booted.")


async def _start_triggers():
    """Boot background watchers from config auto_triggers."""
    if _config is None:
        log.info("No config for triggers — skipping auto-trigger boot")
        return

    from engine.triggers import AppWatcher, BatteryWatcher, NetworkWatcher, iMessageWatcher, FileWatcher
    at = _config.auto_triggers

    tasks = []

    if at.app_events:
        app_map = {t.app: t.mode or t.workflow for t in at.app_events}
        tasks.append(asyncio.create_task(AppWatcher(_engine, app_map).run()))
        log.info("App event trigger started (%d apps)", len(at.app_events))

    if at.battery:
        batt_cfg = [{"below": t.below, "workflow": t.workflow, "mode": t.mode} for t in at.battery]
        tasks.append(asyncio.create_task(BatteryWatcher(_engine, batt_cfg).run()))
        log.info("Battery trigger started")

    if at.network:
        net_cfg = [{"ssid": t.ssid, "workflow": t.workflow, "mode": t.mode} for t in at.network]
        tasks.append(asyncio.create_task(NetworkWatcher(_engine, net_cfg).run()))
        log.info("Network trigger started")

    if at.imessage:
        tasks.append(asyncio.create_task(iMessageWatcher(_engine).run()))
        log.info("iMessage trigger started")

    if at.files:
        file_cfg = [{"path": t.path, "pattern": t.pattern, "workflow": t.workflow} for t in at.files]
        tasks.append(asyncio.create_task(FileWatcher(_engine, file_cfg).run()))
        log.info("File watcher trigger started")

    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)



# ── API ────────────────────────────────────────────────────────────────────────

@app.get("/api/workflows")
async def list_workflows():
    if not _engine:
        raise HTTPException(503, "Engine not initialized")
    return {"workflows": _engine.list_workflows()}


@app.get("/api/status")
async def status():
    checks = {}

    # Ollama
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            r = await client.get("http://localhost:11434/api/tags")
            models = [m["name"] for m in r.json().get("models", [])]
            checks["ollama"] = {"status": "ok", "models": models}
    except Exception as e:
        checks["ollama"] = {"status": "error", "error": str(e)}

    # OpenClaw
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            r = await client.get("http://localhost:18789/health")
            checks["openclaw"] = {"status": "ok"}
    except Exception:
        checks["openclaw"] = {"status": "offline"}

    # MongoDB
    try:
        from motor.motor_asyncio import AsyncIOMotorClient
        client = AsyncIOMotorClient("mongodb://localhost:27017", serverSelectionTimeoutMS=2000)
        await client.admin.command("ping")
        checks["mongodb"] = {"status": "ok"}
    except Exception as e:
        checks["mongodb"] = {"status": "error", "error": str(e)}

    checks["unamosvos"] = {"status": "ok", "version": "2.0.0"}
    checks["workflows"] = len(_engine.list_workflows()) if _engine else 0

    # Windows bridge status
    try:
        from windows_bridge import get_bridge
        bridge = get_bridge()
        checks["windows"] = {"status": "connected" if (bridge and bridge.connected) else "offline"}
    except Exception:
        checks["windows"] = {"status": "not configured"}

    # Current mode (from ~/.mjai/.state.json)
    mode = ""
    try:
        import json as _json
        state = _json.loads((Path.home() / ".mjai" / ".state.json").read_text())
        mode = state.get("current_mode", "")
    except Exception:
        pass

    return {"status": "ok", "mode": mode, "services": checks,
            "timestamp": datetime.now().isoformat()}


@app.get("/api/activity/today")
async def activity_today():
    """Structured activity stats for today (events, time-per-app, sites,
    searches, hourly histogram) — from ~/.mjai/activity/YYYY-MM-DD.jsonl."""
    from engine.activity_tracker import summarize_day_data
    try:
        return summarize_day_data()
    except Exception as e:
        raise HTTPException(500, f"activity summary failed: {e}")


@app.get("/api/activity/summary")
async def activity_summary(day: Optional[str] = None):
    """Plain-text activity summary for a day (?day=YYYY-MM-DD, default today)."""
    from engine.activity_tracker import summarize_day
    if day:
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "day must be YYYY-MM-DD")
    try:
        return PlainTextResponse(summarize_day(day))
    except Exception as e:
        raise HTTPException(500, f"activity summary failed: {e}")


@app.get("/api/runs")
async def recent_runs():
    if not _engine or not _engine._db:
        return {"runs": [], "note": "MongoDB not connected"}
    try:
        cursor = _engine._db.workflow_runs.find({}, {"_id": 0}).sort("started_at", -1).limit(50)
        runs = await cursor.to_list(length=50)
        return {"runs": runs}
    except Exception as e:
        return {"runs": [], "error": str(e)}


@app.post("/webhook/{path:path}")
async def webhook_trigger(path: str, request: Request):
    if not _engine:
        raise HTTPException(503, "Engine not initialized")

    body = {}
    try:
        body = await request.json()
    except Exception:
        pass

    wh_workflows = _engine.get_webhook_workflows()
    full_path = f"/{path}"
    workflow = wh_workflows.get(full_path)
    if not workflow:
        raise HTTPException(404, f"No workflow with webhook path {full_path}")

    asyncio.create_task(
        _engine.execute(workflow, trigger="webhook", extra_ctx={"webhook_body": body})
    )
    return {"queued": True, "workflow": workflow.get("name")}


@app.post("/api/run/{workflow_name}")
async def trigger_workflow(workflow_name: str, request: Request):
    if not _engine:
        raise HTTPException(503, "Engine not initialized")

    body = {}
    try:
        body = await request.json()
    except Exception:
        pass

    wf = _engine._workflows.get(workflow_name)
    if not wf:
        raise HTTPException(404, f"Workflow '{workflow_name}' not found")

    asyncio.create_task(
        _engine.execute(wf, trigger="api", extra_ctx=body)
    )
    return {"queued": True, "workflow": workflow_name}


@app.post("/api/reload")
async def reload_workflows():
    if not _engine:
        raise HTTPException(503, "Engine not initialized")
    _engine.reload()
    return {"reloaded": len(_engine.list_workflows())}


@app.get("/api/memory")
async def get_memory():
    if not _engine or not _engine._memory:
        return {"memory": {}, "note": "Memory store not connected"}
    return {"memory": await _engine._memory.all()}


@app.post("/api/memory/{key}")
async def set_memory(key: str, request: Request):
    if not _engine or not _engine._memory:
        raise HTTPException(503, "Memory store not connected")
    body = await request.json()
    value = body.get("value", body)
    await _engine._memory.set(key, value)
    return {"key": key, "value": value}


@app.delete("/api/memory/{key}")
async def delete_memory(key: str):
    if not _engine or not _engine._memory:
        raise HTTPException(503, "Memory store not connected")
    await _engine._memory.delete(key)
    return {"deleted": key}

# UnamOS — Owner's Manual

*The operating system for Manu Jawahar. Everything runs locally on this Mac.*

UnamOS is a menubar-resident automation OS: a global voice hotkey, focus modes
that reconfigure your Mac, 29 AI workflows, an activity tracker that learns
your patterns, and a nudge engine that talks back only when it's worth it.
Silent by design — no TTS, ever (kill switch: `~/.mjai/.tts_off`, delete it to
re-enable voice output).

---

## The hotkey — `cmd+shift+space`

- **Tap** → hands-free: mic opens, records until ~2s of silence after you
  speak (or tap again to stop early). Spotify/Music pause automatically while
  the mic is open and resume after.
- **Hold** → push-to-talk: records while held, stops on release.

Menubar states: 🎤 listening → 🧠 thinking → ⚙️ workflow running → ✅ result
(or 🤷 didn't catch it — tap and retry). The same states show on the pill.

## The pill

Bottom-center of whichever screen your mouse is on, over everything including
fullscreen apps:

```
┌───────────────────────────────────────────────┐
│  ✦   message text                    [ DEEP ] │
└───────────────────────────────────────────────┘
```

- **✦** — state light: orange while listening, red on errors, otherwise your
  current mode's color
- **chip** — live mode: BOOT amber · DEEP indigo · FLOW teal · REST gray ·
  COMMS orange · ADMIN violet

## Modes

Say the mode or pick it from the menubar. Each one reconfigures apps, DND,
and volume: **BOOT** (morning warm-up) · **DEEP** (focus, distractions hidden)
· **FLOW** (steady work) · **COMMS** (messages/meetings) · **ADMIN**
(errands/inbox) · **REST** (off the clock).

## Voice commands

Say **"help"** anytime for the list (full list also written to
`~/.mjai/voice_commands.txt`). Highlights:

| Say | What happens |
|---|---|
| "daily brief" / "what's the plan" | Morning brief from your git + yesterday + learned patterns, then DEEP mode |
| "what did I do today" / "day review" | Where your time actually went today |
| "how was my week" / "weekly retro" | The week's story: best focus day, biggest leak, one change |
| "what did I search" / "search history" | Recalls anything you searched/browsed in the last 7 days |
| "deep work" / "lock in" | Timed focus session with an AI-chosen task |
| "what changed" / "catch me up" | Git reorientation after time away |
| "summarize this" / "fix grammar" / "translate" | AI transforms whatever is on your clipboard, result back on clipboard |
| "read this link" | Fetches + summarizes the URL on your clipboard |
| "brainstorm" / "what should I build" | Fresh ideas scraped from HN/GitHub/dev.to + Claude |
| "write commit message" | Commit message from your staged diff → clipboard |
| "check messages" | iMessage catch-up, clustered by urgency |
| "this is my home wifi" | One-time: home network → auto-FLOW, unknown networks → DEEP |
| "wrap up" / "wind down" | End-of-day summary / 10pm shutdown routine |

## The learning system

- **Activity tracker** — every 15s (skipping idle), logs the frontmost app,
  window title, browser URL, and extracted search queries to
  `~/.mjai/activity/YYYY-MM-DD.jsonl`. **Local only, never uploaded.**
  Domains listed in `~/.mjai/.activity_ignore` (one per line) are never
  URL-logged — app time still counts.
- **day_review** (9:30pm nightly) — reviews the day, saves up to 3 durable
  patterns to memory.
- **weekly_retro** (Sunday 6pm) — week-scale patterns and one structural
  suggestion.
- **daily_brief** reads those patterns each morning — it gets more *you*
  every day.
- **Proactive nudger** — every 20 min it checks live behavior against learned
  patterns; at most one nudge per 90 min, never 11pm–8am, and only when
  Claude finds something genuinely worth saying (usually it says nothing).

## Scheduled automations

| When | What |
|---|---|
| Weekdays 8:00 | morning_startup — apps, focus, brief |
| Daily 8:00 | read_queue digest |
| Weekdays 8:30 | paper_pulse — arXiv AI/ML digest |
| Daily 9:00 | trend_watch — your niche, no fluff |
| Weekdays 9:00 | slack_digest (needs SLACK_TOKEN in `~/.mjai/env`) |
| Monday 9:00 | code_debt_radio — codebase health |
| Sunday 10:00 | ship_or_drop — picks your ONE project to push |
| Daily 12:00 | revenue_radar — adjacent launches |
| Weekdays 18:00 | evening_wrap |
| Sunday 18:00 | weekly_retro |
| Daily 21:30 | day_review |
| Daily 22:00 | wind_down — dims, quiets, closes editors |

## Dashboard

**http://localhost:7700** — live status + mode, today's activity (time per
app, hourly rhythm, top sites, searches), run any workflow, recent run
history.

## Permissions (already granted — for reference)

Both are required and both survive rebuilds thanks to the stable
"UnamOS Dev Signing" certificate:

- **Accessibility** — System Settings → Privacy & Security → Accessibility
- **Input Monitoring** — System Settings → Privacy & Security → Input
  Monitoring (this is the one that actually gates hotkey key delivery on
  macOS 26)

Plus Microphone (voice) and Full Disk Access (optional, granted).

## Troubleshooting

| Symptom | Fix |
|---|---|
| Hotkey dead | Check both permissions above, then `launchctl kickstart -k gui/501/com.mjai.startup` |
| Menubar icon flickers | `tail -50 ~/.mjai/mjai.log` — look for a crash loop; tell Claude |
| No pill | It renders over fullscreen and on the mouse's screen — if truly absent, check the log for "Overlay:" lines |
| Mic mishears | It pauses music automatically; speak after tapping, ~1s in |
| Something spoke aloud | It never should — verify `~/.mjai/.tts_off` exists |
| App won't start | `lsof -i :7700` for a port squatter, kill it, `launchctl start com.mjai.startup` |

Log: `~/.mjai/mjai.log` · Rebuild: `bash build.sh` (grants persist)

## File map

```
~/.mjai/
├── config.yaml          modes, hotkey, triggers, Claude system prompt
├── workflows/           29 YAML workflows (hot-reloaded on save)
├── activity/            daily activity logs (local only)
├── .activity_ignore     domains never URL-logged
├── .tts_off             TTS kill switch (delete to unmute)
├── .voice_context.json  last voice exchanges (follow-up memory)
├── mjai.log             everything the system does
└── env                  secrets like SLACK_TOKEN=...
```

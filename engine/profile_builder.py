"""
ProfileBuilder — learns who the user is from their local Claude Code history.

Scans ~/.claude/projects/**/*.jsonl (fully local, never uploaded), pulls the
user's own typed messages + any arXiv/paper references, and distills a durable
personal profile: background, interests, active projects, research themes,
technical depth. The profile is saved to ~/.mjai/profile.md and injected into
research / brainstorm / paper workflows so their output is tuned to this user.

Design: cheap and incremental. Raw chats never go to the profile — only the
distilled facts. A content hash skips re-distilling when nothing changed.
"""
import glob
import json
import logging
import re
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
PROFILE_PATH    = Path.home() / ".mjai" / "profile.md"
HASH_PATH       = Path.home() / ".mjai" / ".profile_hash"

# messages that are tool output / system-injected, not the user actually talking
_SKIP_PREFIX = ("<", "Caveat", "[Request interrupted")
_SKIP_SUBSTR = ("system-reminder", "tool_use_error", "local-command")


def _user_text(record: dict) -> str:
    if record.get("type") != "user":
        return ""
    msg = record.get("message", {})
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        txt = content
    elif isinstance(content, list):
        txt = " ".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    else:
        return ""
    txt = txt.strip()
    if not txt:
        return ""
    if txt.startswith(_SKIP_PREFIX) or any(s in txt for s in _SKIP_SUBSTR):
        return ""
    return txt


def gather_corpus(max_chars: int = 60000) -> dict:
    """Collect the user's own prose + arXiv refs + project names from history.
    Returns {"messages": [...], "arxiv": [...], "projects": [...]}."""
    files = glob.glob(str(CLAUDE_PROJECTS / "**" / "*.jsonl"), recursive=True)
    messages, arxiv, projects = [], set(), set()
    for f in files:
        # project name from the dir (…/-Users-manujawahar-workspace-ACID/…)
        m = re.search(r"workspace-([A-Za-z0-9_-]+)", f)
        if m:
            projects.add(m.group(1))
        try:
            for line in open(f, errors="ignore"):
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                t = _user_text(rec)
                if not t:
                    continue
                for a in re.findall(r"arxiv\.org/abs/\S+|\b\d{4}\.\d{4,5}\b", t):
                    arxiv.add(a[:40])
                # keep substantive prose, skip one-word acks
                if 15 < len(t) < 2000 and len(t.split()) > 3:
                    messages.append(re.sub(r"\s+", " ", t))
        except Exception:
            continue

    # De-dup and cap. Prefer longer, more informative messages.
    seen, uniq = set(), []
    for msg in sorted(messages, key=len, reverse=True):
        key = msg[:80]
        if key in seen:
            continue
        seen.add(key)
        uniq.append(msg)
    corpus, total = [], 0
    for msg in uniq:
        if total + len(msg) > max_chars:
            break
        corpus.append(msg)
        total += len(msg)
    return {"messages": corpus, "arxiv": sorted(arxiv), "projects": sorted(projects)}


def corpus_digest(corpus: dict) -> str:
    """Flatten the corpus into a single text blob for a Claude prompt."""
    parts = []
    if corpus["projects"]:
        parts.append("PROJECTS (from workspace dirs): " + ", ".join(corpus["projects"]))
    if corpus["arxiv"]:
        parts.append("ARXIV REFERENCES: " + ", ".join(corpus["arxiv"][:40]))
    parts.append("\nUSER MESSAGES (their own words, newest-agnostic sample):")
    parts.extend(f"- {m}" for m in corpus["messages"])
    return "\n".join(parts)


def load_profile() -> str:
    try:
        return PROFILE_PATH.read_text().strip()
    except Exception:
        return ""


def corpus_hash(corpus: dict) -> str:
    import hashlib
    h = hashlib.sha256()
    h.update(str(len(corpus["messages"])).encode())
    h.update("".join(corpus["arxiv"]).encode())
    h.update("".join(corpus["projects"]).encode())
    return h.hexdigest()[:16]


def is_stale(corpus: dict) -> bool:
    """True if the corpus changed since the last profile build."""
    try:
        return HASH_PATH.read_text().strip() != corpus_hash(corpus)
    except Exception:
        return True


def save_profile(text: str, corpus: dict) -> None:
    PROFILE_PATH.write_text(text.strip() + "\n")
    HASH_PATH.write_text(corpus_hash(corpus))
    log.info("Profile saved (%d chars) to %s", len(text), PROFILE_PATH)

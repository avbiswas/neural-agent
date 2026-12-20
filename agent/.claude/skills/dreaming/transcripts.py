"""Read your past conversations without the noise.

    python3 .claude/skills/dreaming/transcripts.py messages SINCE    # what the person said since SINCE
    python3 .claude/skills/dreaming/transcripts.py context REF [N]   # N messages either side of one

SINCE is a UTC time like 2026-11-26T08:00:00Z. REF is what `messages` prints
in front of each message (history:YYYY-MM-DD:idx or session:line).
Reads the engine-agnostic `history/` log (works for agy, claude, codex, ...)
and falls back to Claude Code's session files if no history entries exist.
"""
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SESSIONS = Path.home() / ".claude" / "projects"  # HOME is the agent's own home
HISTORY = Path.cwd() / "history"
NOT_THE_PERSON = ("A follow-up you scheduled", "A schedule you set", "Time to dream", "Time to commit", "[Site chat]")
HEADER_RE = re.compile(r"^## (\d{2}:\d{2}) · (.+)$")


def history_turns(path: Path):
    """Parse one history/YYYY-MM-DD.md file into [(idx, who, iso_utc, text)]."""
    date_str = path.stem  # YYYY-MM-DD
    turns, idx = [], 0
    blocks = re.split(r"(?m)^(?=## \d{2}:\d{2} · )", path.read_text())
    for block in blocks:
        lines = block.strip().splitlines()
        if not lines:
            continue
        m = HEADER_RE.match(lines[0])
        if not m:
            continue
        hhmm, where = m.groups()
        if where.startswith("sent by") or where.startswith("site chat"):
            continue
        body = "\n".join(lines[1:]).strip()
        try:
            local_dt = datetime.strptime(f"{date_str} {hhmm}", "%Y-%m-%d %H:%M").astimezone()
            ts = local_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            ts = f"{date_str}T{hhmm}:00Z"
        you_match = re.search(r"\*\*You:\*\*\s*(.*?)(?:\n\n\*\*Agent:\*\*|\Z)", body, re.S)
        agent_match = re.search(r"\*\*Agent:\*\*\s*(.*)", body, re.S)
        if you_match and you_match.group(1).strip():
            turns.append((idx, "person", ts, you_match.group(1).strip()))
            idx += 1
        if agent_match and agent_match.group(1).strip():
            turns.append((idx, "agent", ts, agent_match.group(1).strip()))
            idx += 1
    return turns


def claude_conversation(path: Path):
    """[(line, who, timestamp, text)] for one Claude session file."""
    turns = []
    for line, raw in enumerate(path.read_text().splitlines()):
        entry = json.loads(raw)
        content = entry.get("message", {}).get("content")
        if entry.get("type") == "user" and isinstance(content, str):
            turns.append((line, "person", entry["timestamp"], content))
        elif entry.get("type") == "assistant":
            text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
            if text:
                turns.append((line, "agent", entry["timestamp"], text))
    return turns


def show(ref, who, timestamp, text, limit=None):
    text = text if limit is None or len(text) <= limit else text[:limit] + " …"
    print(f"[{ref}] {timestamp[:16].replace('T', ' ')} {who}: " + text.replace("\n", "\n    "))


command, args = sys.argv[1], sys.argv[2:]
if command == "messages":
    since = args[0]
    found_history = False
    if HISTORY.is_dir():
        for path in sorted(HISTORY.glob("????-??-??.md")):
            for idx, who, ts, text in history_turns(path):
                if who == "person" and ts > since:
                    show(f"history:{path.stem}:{idx}", who, ts, text)
                    found_history = True
    if not found_history and SESSIONS.is_dir():
        for path in sorted(SESSIONS.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime):
            turns = claude_conversation(path)
            if not turns or turns[0][3].startswith(NOT_THE_PERSON):
                continue
            for line, who, timestamp, text in turns:
                if who == "person" and timestamp > since:
                    show(f"{path.stem[:8]}:{line}", who, timestamp, text)
elif command == "context":
    ref = args[0]
    around = int(args[1]) if len(args) > 1 else 3
    if ref.startswith("history:"):
        _, date_str, idx_str = ref.split(":")
        turns = history_turns(HISTORY / f"{date_str}.md")
        at = next(i for i, turn in enumerate(turns) if turn[0] == int(idx_str))
        for turn in turns[max(0, at - around):at + around + 1]:
            show(f"history:{date_str}:{turn[0]}", *turn[1:], limit=600)
    else:
        session, line = ref.split(":")
        path = next(SESSIONS.glob(f"*/{session}*.jsonl"))
        turns = claude_conversation(path)
        at = next(i for i, turn in enumerate(turns) if turn[0] == int(line))
        for turn in turns[max(0, at - around):at + around + 1]:
            show(f"{session}:{turn[0]}", *turn[1:], limit=600)
else:
    print(__doc__)

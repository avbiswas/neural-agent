"""Haiku as a player in a page's game (window.site.haiku, see web/sites.py).

A site describes its roles in sites/<site>/haiku.json, which is never served:
    {"guesser": {"system": "You guess words...",
                 "tools": [{"name": "guess", "description": "...", "inputSchema": {...}}]}}
Each game is one session of the claude CLI with that system prompt, kept open
between messages. It has no built-in tools: it answers by calling one of the
role's own MCP tools (game_mcp.py), and that call is all the page gets back.
This runs in the runner, which has the Claude login; the page never sees it.
"""
import json
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from harness.agent import AGENT_HOME, WORKSPACE, agent_env
from harness.engines import ENGINES

HOME = AGENT_HOME / "games"   # its own folder, so only game sessions can be resumed from here
MAX_LIVE = 4                  # open processes; the one idle longest makes way (its session can be resumed)
IDLE = 600                    # seconds
TIMEOUT = 30
NUDGE = "Answer by calling one of your tools."
live = {}                     # session id -> Session
lock = threading.Lock()


class Gone(Exception):
    """The session can't be continued: the page starts a new one."""


class Busy(Exception):
    """Every process is in the middle of a move."""


class Session:
    def __init__(self, site, role, session=None):
        file = WORKSPACE / "sites" / site / "haiku.json"
        spec = json.loads(file.read_text())[role]
        self.key, self.id, self.used, self.busy = (site, role), session or str(uuid.uuid4()), time.time(), threading.Lock()
        self.events = queue.Queue()
        self.owed = 0  # turns still running: the page has its answer at the tool call, the turn ends a little later
        engine = ENGINES["claude"]
        server = {"command": sys.executable, "args": [str(Path(__file__).with_name("game_mcp.py")), str(file), role]}
        HOME.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [shutil.which(engine.binary) or engine.binary, "-p", "--model", "haiku", "--tools", "",
             "--setting-sources", "", "--disable-slash-commands", "--system-prompt", spec["system"],
             "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {"game": server}}),
             "--allowedTools", *[f"mcp__game__{t['name']}" for t in spec["tools"]],
             "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
             *(["--resume", session] if session else ["--session-id", self.id])],
            cwd=HOME, env={**agent_env(engine), "MAX_THINKING_TOKENS": "0", "ENABLE_TOOL_SEARCH": "false"},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.proc.stdout:
            try:
                self.events.put(json.loads(line))
            except ValueError:
                pass
        self.events.put(None)

    def next(self, deadline):
        try:
            event = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
        except queue.Empty:
            raise TimeoutError("no answer in time")
        if event is None:
            raise Gone
        if event.get("type") == "result":
            self.owed -= 1
        return event

    def write(self, text):
        message = {"type": "user", "message": {"role": "user", "content": text}}
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        self.proc.stdin.flush()
        self.owed += 1

    def send(self, text):
        deadline = time.monotonic() + TIMEOUT
        while self.owed > 0:
            self.next(deadline)
        self.write(text)
        nudged = False
        while True:
            event = self.next(deadline)
            if event.get("type") == "assistant":
                for block in event["message"].get("content", []):
                    if block.get("type") == "tool_use":
                        return {"tool": block["name"].removeprefix("mcp__game__"), "args": block.get("input") or {}}
            elif event.get("type") == "result":
                if event.get("is_error"):
                    if "No conversation found" in json.dumps(event):
                        raise Gone
                    raise RuntimeError(str(event.get("result"))[:300])
                if nudged:
                    raise RuntimeError("it did not call a tool")
                nudged = True
                self.write(NUDGE)

    def close(self):
        self.proc.kill()
        self.proc.wait()


def drop(session):
    with lock:
        if live.get(session.id) is session:
            del live[session.id]
    session.close()


def find(site, role, wanted):
    with lock:
        session = live.get(wanted)
        if session and session.key == (site, role) and session.proc.poll() is None:
            session.used = time.time()
            return session
        idle = sorted((s for s in live.values() if not s.busy.locked()), key=lambda s: s.used)
        old = [live.pop(s.id) for s in idle[:max(0, len(live) - MAX_LIVE + 1)]]
        if len(live) >= MAX_LIVE:
            raise Busy("all sessions are in use")
        if session and session.key != (site, role):
            raise Gone
        session = Session(site, role, wanted)
        live[session.id] = session
    for s in old:
        s.close()
    return session


def sweep():
    while True:
        time.sleep(60)
        for s in list(live.values()):
            if time.time() - s.used > IDLE and not s.busy.locked():
                drop(s)


def play(request):
    """{"session", "tool", "args"}; without a message it only starts the session, so the first answer is quick."""
    session = None
    try:
        wanted = request.get("session")
        if wanted and not re.fullmatch(r"[0-9a-f-]{36}", str(wanted)):
            raise Gone
        for tries in range(20):  # all processes in the middle of a move: one is free in a moment
            try:
                session = find(request["site"], request["role"], wanted)
                break
            except Busy:
                if tries == 19:
                    raise
                time.sleep(0.5)
        if not request.get("message"):
            return {"session": session.id}
        with session.busy:
            return {"session": session.id, **session.send(request["message"])}
    except (Gone, BrokenPipeError):
        if session:
            drop(session)
        return {"error": "gone"}
    except Exception as error:  # the reason goes to the log, never to the page
        if session:
            drop(session)
        print(f"haiku: {request.get('site')}/{request.get('role')}: {type(error).__name__}: {error}")
        return {"error": "failed"}


threading.Thread(target=sweep, daemon=True).start()

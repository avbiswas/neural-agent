"""Engine-agnostic sandboxed AI sessions for private sites (window.site.ai).

A site defines roles in sites/<site>/ai.json (or legacy haiku.json), neither of
which is served to browsers:
    {"guesser": {"system": "You guess words...",
                 "tools": [{"name": "guess", "description": "...", "inputSchema": {...}}]}}

Optional overrides: a role (or request) may set "agent" or "model"; otherwise
the configured "site" role default from Admin (data/agents.json) is used.
Runs inside the runner container so pages never see credentials or shell tools:
  - claude: persistent stream-json process with --tools "" and site_ai_mcp.py
  - agy:    persistent stream-json process with --json-schema in an empty cwd
  - codex:  codex exec / resume --sandbox read-only --output-schema per turn
"""
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from harness.agent import AGENT_HOME, WORKSPACE, agent_env, load_config, resolve_target
from harness.engines import get_engine

HOME = AGENT_HOME / "site-ai"  # isolated empty working dir for site AI sessions
CONFIG_FILES = ("ai.json", "haiku.json")
MAX_LIVE = 4                   # open sessions; the longest-idle one makes way
IDLE = 600                     # seconds before an idle session is closed
TIMEOUT = 45                   # seconds per move
NUDGE = "Answer by calling one of your tools."
SESSION_RE = re.compile(r"^[0-9a-f-]{36}$")

live: dict[str, "SiteSession"] = {}
lock = threading.Lock()


class Gone(Exception):
    """The session can't be continued: the page starts a new one."""


class Busy(Exception):
    """Every session slot is in the middle of a move."""


def find_config(site: str) -> Path:
    base = WORKSPACE / "sites" / site
    for filename in CONFIG_FILES:
        path = base / filename
        if path.is_file():
            return path
    raise FileNotFoundError(f"No site AI config for {site!r}")


def load_role(site: str, role: str) -> tuple[Path, dict]:
    path = find_config(site)
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or role not in data or not isinstance(data[role], dict):
        raise KeyError(f"Unknown role {role!r} in {path.name}")
    spec = data[role]
    if not isinstance(spec.get("tools"), list) or not spec["tools"]:
        raise ValueError(f"Role {role!r} must define a non-empty tools list")
    return path, spec


def _normalize_schema(schema: dict | None) -> dict:
    """Normalize a tool's inputSchema into strict JSON Schema accepted by both
    Codex (--output-schema) and Agy (--json-schema)."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    out = {}
    for k, v in schema.items():
        if k == "properties" and isinstance(v, dict):
            out["properties"] = {pk: _normalize_schema(pv) if isinstance(pv, dict) else pv for pk, pv in v.items()}
        elif k == "items" and isinstance(v, dict):
            out["items"] = _normalize_schema(v)
        elif k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
            out[k] = [_normalize_schema(item) if isinstance(item, dict) else item for item in v]
        else:
            out[k] = v
    if out.get("type") == "object" or "properties" in out:
        out.setdefault("type", "object")
        props = out.setdefault("properties", {})
        out["additionalProperties"] = False
        # OpenAI strict mode requires every declared property in `required`.
        req = list(out.get("required") or [])
        for key in props:
            if key not in req:
                req.append(key)
        out["required"] = req
    return out


def tools_to_schema(tools: list[dict]) -> dict:
    """Build a strict JSON Schema for {"tool": "<name>", "args": {...}}."""
    names = [t["name"] for t in tools]
    if len(tools) == 1:
        args_schema = _normalize_schema(tools[0].get("inputSchema"))
    else:
        args_schema = {"anyOf": [_normalize_schema(t.get("inputSchema")) for t in tools]}
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "tool": {"type": "string", "enum": names},
            "args": args_schema,
        },
        "required": ["tool", "args"],
    }


def format_schema_system(system: str, tools: list[dict]) -> str:
    """System instructions for JSON-schema engines (agy, codex)."""
    tool_lines = []
    for t in tools:
        desc = (t.get("description") or "").strip()
        schema = json.dumps(t.get("inputSchema") or {}, ensure_ascii=False)
        line = f'- "{t["name"]}"'
        if desc:
            line += f": {desc}"
        line += f" | args schema: {schema}"
        tool_lines.append(line)
    parts = [system.strip()] if system and system.strip() else []
    parts.append(
        "You are answering for an interactive web page. Do NOT use any shell, file, "
        "web, or MCP tools. Always respond ONLY with a JSON object of the form "
        '{"tool": "<name>", "args": {...}} using one of these actions:\n'
        + "\n".join(tool_lines)
    )
    return "\n\n".join(parts)


def parse_tool_reply(raw, tools: list[dict]) -> dict:
    """Extract and validate {"tool": str, "args": dict} from a structured response."""
    allowed = {t["name"] for t in tools}
    data = raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z0-9_-]*\s*|\s*```$", "", text).strip()
        try:
            data = json.loads(text)
        except ValueError:
            # Handle rare multi-line output where the final JSON object is on the last line.
            parsed = None
            for line in reversed(text.splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        parsed = json.loads(line)
                        break
                    except ValueError:
                        continue
            if parsed is None:
                raise RuntimeError(f"invalid JSON reply: {text[:160]}")
            data = parsed
    if not isinstance(data, dict):
        raise RuntimeError("reply was not a JSON object")
    tool = data.get("tool")
    args = data.get("args")
    if tool not in allowed or not isinstance(args, dict):
        raise RuntimeError(f"invalid tool call: {tool!r}")
    return {"tool": tool, "args": args}


def resolve_site_target(spec: dict, request: dict):
    """Resolve (engine, concrete_model, extra_system) for a site AI session."""
    config = load_config()
    req_agent = (request.get("agent") or spec.get("agent") or config.get("SITE_AI_AGENT") or "").strip() or None
    req_model = (request.get("model") or spec.get("model") or config.get("SITE_AI_MODEL") or "").strip() or None
    engine, model, sys_prompt, _, _ = resolve_target(
        agent_name=req_agent,
        role="site",
        model=req_model,
        system="",
    )
    return engine, model, sys_prompt


def _kill_proc(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


class SiteSession:
    def __init__(self, key: tuple, session_id: str | None = None):
        self.key = key
        self.id = session_id or str(uuid.uuid4())
        self.used = time.time()
        self.busy = threading.Lock()

    def alive(self) -> bool:
        return True

    def send(self, text: str) -> dict:
        raise NotImplementedError

    def close(self) -> None:
        pass


class ClaudeSiteSession(SiteSession):
    """Persistent Claude CLI stream-json process with zero built-in tools and site_ai_mcp.py."""

    def __init__(self, key: tuple, config_path: Path, role: str, spec: dict,
                 engine, model: str, extra_system: str, session_id: str | None = None):
        super().__init__(key, session_id)
        self.events: queue.Queue = queue.Queue()
        self.owed = 0
        system = "\n\n".join(p for p in ((spec.get("system") or "").strip(), extra_system.strip()) if p)
        server = {"command": sys.executable, "args": [str(Path(__file__).with_name("site_ai_mcp.py")), str(config_path), role]}
        HOME.mkdir(parents=True, exist_ok=True)
        binary = shutil.which(engine.binary) or engine.binary
        self.proc = subprocess.Popen(
            [binary, "-p", "--model", model, "--tools", "",
             "--setting-sources", "", "--disable-slash-commands", "--system-prompt", system,
             "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {"site_ai": server}}),
             "--allowedTools", *[f"mcp__site_ai__{t['name']}" for t in spec["tools"]],
             "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
             *(["--resume", session_id] if session_id else ["--session-id", self.id])],
            cwd=HOME,
            env={**agent_env(engine), "MAX_THINKING_TOKENS": "0", "ENABLE_TOOL_SEARCH": "false"},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        threading.Thread(target=self._read, daemon=True).start()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def _read(self):
        for line in self.proc.stdout:
            try:
                self.events.put(json.loads(line))
            except ValueError:
                pass
        self.events.put(None)

    def _next(self, deadline: float):
        try:
            event = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
        except queue.Empty:
            raise TimeoutError("no answer in time")
        if event is None:
            raise Gone
        if event.get("type") == "result":
            self.owed -= 1
        return event

    def _write(self, text: str):
        message = {"type": "user", "message": {"role": "user", "content": text}}
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        self.proc.stdin.flush()
        self.owed += 1

    def send(self, text: str) -> dict:
        deadline = time.monotonic() + TIMEOUT
        while self.owed > 0:
            self._next(deadline)
        self._write(text)
        nudged = False
        while True:
            event = self._next(deadline)
            if event.get("type") == "assistant":
                for block in event["message"].get("content", []):
                    if block.get("type") == "tool_use":
                        name = block["name"].removeprefix("mcp__site_ai__")
                        return {"tool": name, "args": block.get("input") or {}}
            elif event.get("type") == "result":
                if event.get("is_error"):
                    if "No conversation found" in json.dumps(event):
                        raise Gone
                    raise RuntimeError(str(event.get("result"))[:300])
                if nudged:
                    raise RuntimeError("it did not call a tool")
                nudged = True
                self._write(NUDGE)

    def close(self) -> None:
        _kill_proc(self.proc)


class AgySiteSession(SiteSession):
    """Persistent Agy CLI stream-json process with --json-schema in an isolated empty cwd."""

    def __init__(self, key: tuple, spec: dict, engine, model: str,
                 extra_system: str, session_id: str | None = None):
        if session_id:
            # Unknown session id after eviction/restart: trigger client recap recovery.
            raise Gone
        super().__init__(key, None)
        self.tools = spec["tools"]
        self.engine = engine
        self.sent_first = False
        system = "\n\n".join(p for p in ((spec.get("system") or "").strip(), extra_system.strip()) if p)
        self.system_prefix = format_schema_system(system, self.tools)
        self.events: queue.Queue = queue.Queue()
        HOME.mkdir(parents=True, exist_ok=True)
        self.schema_file = Path(tempfile.mkstemp(prefix="site-ai-", suffix=".json", dir=HOME)[1])
        self.schema_file.write_text(json.dumps(tools_to_schema(self.tools)))
        binary = shutil.which(engine.binary) or engine.binary
        self.proc = subprocess.Popen(
            [binary, "--input-format", "stream-json", "--output-format", "stream-json",
             "--no-server", "--disable-slash-commands", "--model", model,
             "--effort", "low", "--json-schema", str(self.schema_file)],
            cwd=HOME, env=agent_env(engine),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        threading.Thread(target=self._read, daemon=True).start()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def _read(self):
        for line in self.proc.stdout:
            try:
                self.events.put(json.loads(line))
            except ValueError:
                pass
        self.events.put(None)

    def send(self, text: str) -> dict:
        deadline = time.monotonic() + TIMEOUT
        prompt = f"{self.system_prefix}\n\n{text}" if not self.sent_first else text
        msg = self.engine.format_user_message(prompt)
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()
        self.sent_first = True
        while True:
            try:
                event = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError("no answer in time")
            if event is None:
                raise Gone
            if event.get("event") == "result":
                res = event.get("result") or {}
                status = res.get("status", "")
                if status != "SUCCESS":
                    err = res.get("error") or f"agy status {status}"
                    if self.engine.session_not_found(err):
                        raise Gone
                    raise RuntimeError(err[:300])
                raw = res.get("structured_output")
                if raw is None:
                    raw = res.get("response") or ""
                return parse_tool_reply(raw, self.tools)

    def close(self) -> None:
        _kill_proc(self.proc)
        try:
            self.schema_file.unlink(missing_ok=True)
        except OSError:
            pass


class CodexSiteSession(SiteSession):
    """Turn-based Codex CLI session using read-only sandbox + --output-schema + exec resume."""

    def __init__(self, key: tuple, spec: dict, engine, model: str,
                 extra_system: str, session_id: str | None = None):
        if session_id:
            raise Gone
        super().__init__(key, None)
        self.tools = spec["tools"]
        self.engine = engine
        self.model = model
        self.thread_id: str | None = None
        system = "\n\n".join(p for p in ((spec.get("system") or "").strip(), extra_system.strip()) if p)
        self.developer_instructions = format_schema_system(system, self.tools)
        HOME.mkdir(parents=True, exist_ok=True)
        self.schema_file = Path(tempfile.mkstemp(prefix="site-ai-", suffix=".json", dir=HOME)[1])
        self.schema_file.write_text(json.dumps(tools_to_schema(self.tools)))

    def send(self, text: str) -> dict:
        binary = shutil.which(self.engine.binary) or self.engine.binary
        if not self.thread_id:
            cmd = [
                binary, "exec", "--json", "--skip-git-repo-check",
                "--sandbox", "read-only", "--ignore-user-config", "--ignore-rules",
                "--no-subagents", "--effort", "low", "--model", self.model,
                "-C", str(HOME),
                "-c", "developer_instructions=" + json.dumps(self.developer_instructions, ensure_ascii=False),
                "--output-schema", str(self.schema_file), "-",
            ]
        else:
            cmd = [
                binary, "exec", "resume", "--json", "--skip-git-repo-check",
                "--ignore-user-config", "--ignore-rules", "--effort", "low",
                "--model", self.model, "--output-schema", str(self.schema_file),
                self.thread_id, "-",
            ]
        proc = subprocess.run(
            cmd, cwd=HOME, env=agent_env(self.engine), input=text,
            text=True, capture_output=True, timeout=TIMEOUT,
        )
        engine = get_engine("codex")
        last_result = None
        for line in proc.stdout.splitlines():
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            for ev in engine.parse_event(raw):
                if ev["type"] == "result":
                    last_result = ev
        if engine.thread_id:
            self.thread_id = engine.thread_id
        if last_result and last_result.get("is_error"):
            err = last_result.get("error") or "codex turn failed"
            if engine.session_not_found(err):
                raise Gone
            raise RuntimeError(err[:300])
        if proc.returncode != 0 and not (last_result and last_result.get("text")):
            err = (proc.stderr or "").strip()[-300:] or f"codex exited {proc.returncode}"
            if engine.session_not_found(err):
                raise Gone
            raise RuntimeError(err)
        answer = (last_result or {}).get("text") or engine.answer
        return parse_tool_reply(answer, self.tools)

    def close(self) -> None:
        try:
            self.schema_file.unlink(missing_ok=True)
        except OSError:
            pass


def _create_session(key: tuple, config_path: Path, role: str, spec: dict,
                    engine, model: str, extra_system: str, wanted: str | None) -> SiteSession:
    if engine.name == "claude":
        return ClaudeSiteSession(key, config_path, role, spec, engine, model, extra_system, wanted)
    if engine.name == "agy":
        return AgySiteSession(key, spec, engine, model, extra_system, wanted)
    if engine.name == "codex":
        return CodexSiteSession(key, spec, engine, model, extra_system, wanted)
    raise RuntimeError(f"Unsupported engine for site AI: {engine.name}")


def drop(session: SiteSession) -> None:
    with lock:
        if live.get(session.id) is session:
            del live[session.id]
    session.close()


def find(site: str, role: str, wanted: str | None, request: dict) -> SiteSession:
    config_path, spec = load_role(site, role)
    engine, model, extra_system = resolve_site_target(spec, request)
    key = (site, role, engine.name, model)
    with lock:
        session = live.get(wanted) if wanted else None
        if session and session.key == key and session.alive():
            session.used = time.time()
            return session
        idle = sorted((s for s in live.values() if not s.busy.locked()), key=lambda s: s.used)
        old = [live.pop(s.id) for s in idle[:max(0, len(live) - MAX_LIVE + 1)]]
        if len(live) >= MAX_LIVE:
            raise Busy("all sessions are in use")
        if session and session.key != key:
            raise Gone
        session = _create_session(key, config_path, role, spec, engine, model, extra_system, wanted)
        live[session.id] = session
    for s in old:
        s.close()
    return session


def sweep() -> None:
    while True:
        time.sleep(60)
        for s in list(live.values()):
            if time.time() - s.used > IDLE and not s.busy.locked():
                drop(s)


def play(request: dict) -> dict:
    """{"session", "tool", "args"}; without a message it only starts the session."""
    session = None
    try:
        wanted = request.get("session")
        if wanted and not SESSION_RE.fullmatch(str(wanted)):
            raise Gone
        for tries in range(20):
            try:
                session = find(request["site"], request["role"], wanted, request)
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
        print(f"site_ai: {request.get('site')}/{request.get('role')}: {type(error).__name__}: {error}")
        return {"error": "failed"}


threading.Thread(target=sweep, daemon=True).start()

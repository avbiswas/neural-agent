"""Shared registry of named agents and per-role defaults (data/agents.json).

Stored in the shared `harness-data` volume so edits on the Admin page take
effect immediately in worker, mcp, scheduler, and runner without restarts.
"""
import json
import os
import re
import socket
import time
from pathlib import Path

from harness.engines import ENGINES

REGISTRY_PATH = Path(os.environ.get("AGENTS_CONFIG", Path(__file__).parents[1] / "data" / "agents.json"))
AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
ROLES = ("chat", "heavy", "dream", "commit", "timer", "site")

CODEX_DEFAULTS = dict.fromkeys(ROLES, "codex")
CLAUDE_DEFAULTS = {
    "chat": "claude-sonnet",
    "heavy": "claude-opus",
    "dream": "claude-opus",
    "commit": "claude-sonnet",
    "timer": "claude-sonnet",
    "site": "claude-haiku",
}
AGY_DEFAULTS = {
    "chat": "neon",
    "heavy": "neon",
    "dream": "neon",
    "commit": "neon",
    "timer": "neon",
    "site": "neon",
}

DEFAULT_REGISTRY = {
    "defaults": dict(AGY_DEFAULTS),
    "agents": {
        "codex": {
            "engine": "codex",
            "model": "default",
            "description": "OpenAI Codex CLI.",
            "system_prompt": "",
            "extra_args": [],
            "enabled": True,
        },
        "neon": {
            "engine": "agy",
            "model": "gemini-4-neon-medium",
            "description": "Default personal assistant powered by Gemini 4 Neon via Antigravity CLI.",
            "system_prompt": "",
            "extra_args": [],
            "enabled": True,
        },
        "neon-high": {
            "engine": "agy",
            "model": "gemini-4-neon-high",
            "description": "High-reasoning Gemini 4 Neon agent for deep research, architecture, and complex coding.",
            "system_prompt": "",
            "extra_args": [],
            "enabled": True,
        },
        "claude-haiku": {
            "engine": "claude",
            "model": "haiku",
            "description": "Fast, lightweight Claude Haiku agent via Claude Code CLI.",
            "system_prompt": "",
            "extra_args": [],
            "enabled": True,
        },
        "claude-sonnet": {
            "engine": "claude",
            "model": "sonnet",
            "description": "Fast Claude Sonnet agent via Claude Code CLI.",
            "system_prompt": "",
            "extra_args": [],
            "enabled": True,
        },
        "claude-opus": {
            "engine": "claude",
            "model": "opus",
            "description": "Deep-reasoning Claude Opus agent via Claude Code CLI.",
            "system_prompt": "",
            "extra_args": [],
            "enabled": True,
        },
    },
}


def _probe_runner_engines() -> dict:
    """Best-effort health probe to runner:9000 (with brief startup retries) so
    first-boot seeding picks Claude defaults automatically for Claude-only installs."""
    runner = os.environ.get("RUNNER", "127.0.0.1:9000")
    try:
        host, port = runner.split(":")
        port_num = int(port)
    except ValueError:
        return {}
    for attempt in range(6):
        try:
            with socket.create_connection((host, port_num), timeout=2.0) as sock:
                sock.settimeout(5.0)
                sock.sendall(b'{"type":"health"}\n')
                line = sock.makefile("r").readline()
                engines = (json.loads(line) if line else {}).get("engines") or {}
                if engines:
                    return engines
        except (OSError, ValueError):
            if attempt < 5:
                time.sleep(0.5)
    return {}


def _detect_initial_defaults() -> tuple[dict, bool]:
    """Return (defaults, confident). Only persist on first boot when confident."""
    explicit = os.environ.get("AGENT_ENGINE", "").strip().lower()
    if explicit == "codex":
        return dict(CODEX_DEFAULTS), True
    if explicit == "claude":
        return dict(CLAUDE_DEFAULTS), True
    if explicit == "agy":
        return dict(AGY_DEFAULTS), True
    engines = _probe_runner_engines()
    if engines:
        agy_ok = bool((engines.get("agy") or {}).get("authenticated"))
        claude_ok = bool((engines.get("claude") or {}).get("authenticated"))
        if claude_ok and not agy_ok:
            return dict(CLAUDE_DEFAULTS), True
        if agy_ok:
            return dict(AGY_DEFAULTS), True
        if (engines.get("codex") or {}).get("authenticated"):
            return dict(CODEX_DEFAULTS), True
        return dict(AGY_DEFAULTS), False
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return dict(CLAUDE_DEFAULTS), True
    return dict(AGY_DEFAULTS), False


def _copy_default():
    data = json.loads(json.dumps(DEFAULT_REGISTRY))
    defaults, _ = _detect_initial_defaults()
    data["defaults"] = defaults
    return data


def load_registry() -> dict:
    """Load data/agents.json, seeding defaults on first access."""
    if not REGISTRY_PATH.exists():
        data = json.loads(json.dumps(DEFAULT_REGISTRY))
        defaults, confident = _detect_initial_defaults()
        data["defaults"] = defaults
        if confident:
            try:
                save_registry(data)
            except OSError:
                pass  # read-only container (e.g. runner) just uses in-memory defaults
        return data
    try:
        raw = REGISTRY_PATH.read_text().strip()
        data = json.loads(raw) if raw else _copy_default()
    except (OSError, ValueError):
        return _copy_default()
    if not isinstance(data, dict):
        return _copy_default()
    saved_defaults = data.get("defaults") or {}
    defaults = {**DEFAULT_REGISTRY["defaults"], **saved_defaults}
    agents = data.get("agents") if isinstance(data.get("agents"), dict) else {}
    if "site" not in saved_defaults and saved_defaults.get("chat"):
        chat_name = saved_defaults["chat"]
        chat_cfg = agents.get(chat_name) or {}
        if chat_cfg.get("engine") == "claude" and "claude-haiku" in agents:
            defaults["site"] = "claude-haiku"
        elif chat_name in agents:
            defaults["site"] = chat_name
    return {"defaults": defaults, "agents": agents}


def save_registry(data: dict) -> None:
    """Atomically write data/agents.json."""
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY_PATH.with_name(f".{REGISTRY_PATH.name}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(REGISTRY_PATH)


def list_agents(include_disabled: bool = False) -> dict[str, dict]:
    agents = load_registry()["agents"]
    if include_disabled:
        return agents
    return {name: cfg for name, cfg in agents.items() if cfg.get("enabled", True)}


def get_agent(name: str) -> dict | None:
    if not name:
        return None
    return load_registry()["agents"].get(name.strip().lower())


def get_default_agent(role: str = "chat") -> str | None:
    reg = load_registry()
    name = reg["defaults"].get(role) or reg["defaults"].get("chat")
    if name and name in reg["agents"] and reg["agents"][name].get("enabled", True):
        return name
    for candidate, cfg in reg["agents"].items():
        if cfg.get("enabled", True):
            return candidate
    return None


def upsert_agent(name: str, *, engine: str, model: str, description: str = "",
                 system_prompt: str = "", extra_args: list[str] | None = None,
                 enabled: bool = True) -> dict:
    slug = name.strip().lower()
    if not AGENT_NAME_RE.match(slug):
        raise ValueError("Agent name must be lowercase letters, numbers, '-' or '_' (max 48 chars).")
    eng = engine.strip().lower()
    if eng not in ENGINES:
        raise ValueError(f"Unknown engine {eng!r}. Available: {', '.join(sorted(ENGINES))}")
    if not model.strip():
        raise ValueError("Model cannot be empty.")
    reg = load_registry()
    reg["agents"][slug] = {
        "engine": eng,
        "model": model.strip(),
        "description": description.strip(),
        "system_prompt": system_prompt.strip(),
        "extra_args": [a for a in (extra_args or []) if a],
        "enabled": bool(enabled),
    }
    save_registry(reg)
    return reg["agents"][slug]


def delete_agent(name: str) -> bool:
    slug = name.strip().lower()
    reg = load_registry()
    if slug not in reg["agents"]:
        return False
    del reg["agents"][slug]
    fallback = next((k for k, v in reg["agents"].items() if v.get("enabled", True)), "")
    for role, target in list(reg["defaults"].items()):
        if target == slug:
            reg["defaults"][role] = fallback
    save_registry(reg)
    return True


def set_defaults(updates: dict[str, str]) -> dict:
    reg = load_registry()
    if "codex" in updates.values():
        reg["agents"].setdefault("codex", DEFAULT_REGISTRY["agents"]["codex"])
    for role, target in updates.items():
        if role in ROLES and target in reg["agents"]:
            reg["defaults"][role] = target
    save_registry(reg)
    return reg["defaults"]

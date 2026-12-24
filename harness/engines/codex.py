"""OpenAI Codex CLI, one exec process per turn."""
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from harness.engines.base import Engine


class CodexEngine(Engine):
    name = binary = "codex"
    default_model = "gpt-5.4"
    model_aliases = dict.fromkeys(("fast", "sonnet", "heavy", "opus"), default_model)
    streaming_input = False

    def __init__(self):
        self._catalog_lock = threading.Lock()
        self._catalog = {}
        self._refresh_at = 0
        self.thread_id = None
        self.answer = ""
        self.last_error = ""

    def resolve_model(self, model, config):
        if model in ("heavy", "opus"):
            return config.get("CODEX_HEAVY_MODEL") or config.get("AGENT_HEAVY_MODEL") or super().resolve_model(None, config)
        return super().resolve_model(model, config)

    def model_catalog(self, home: Path) -> dict:
        """Read the signed-in CLI catalog. Only expose selectable IDs and names."""
        with self._catalog_lock:
            if time.monotonic() < self._refresh_at:
                return self._catalog
            try:
                status = subprocess.run(
                    ["codex", "debug", "models"], env={"HOME": str(home), "PATH": os.environ["PATH"]},
                    capture_output=True, check=True, timeout=6)
                models = json.loads(status.stdout)["models"]
                choices = {m["slug"]: m.get("display_name") or m["slug"] for m in models
                           if m.get("visibility") == "list" and m.get("slug")}
                if choices:
                    self._catalog = choices
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
                pass  # Keep the last successful refresh through a temporary outage.
            self._refresh_at = time.monotonic() + (300 if self._catalog else 30)
            return self._catalog

    def health_check(self, agent_home: Path, config: dict) -> dict:
        installed = shutil.which(self.binary) is not None
        ok = False
        detail = "codex not found"
        if installed:
            try:
                status = subprocess.run(
                    ["codex", "login", "status"], capture_output=True, timeout=5,
                    env={"HOME": str(agent_home), "PATH": os.environ["PATH"]})
                ok = status.returncode == 0
                detail = "signed in" if ok else "Run codex login --device-auth in the runner"
            except (OSError, subprocess.TimeoutExpired):
                detail = "Codex login check failed"
        return {"installed": installed, "authenticated": ok, "detail": detail}

    def build_command(self, *, session_id, model, tools, system, harness, fork,
                      disallowed_tools, extra, mcp_url):
        args = ["exec", "--json", "--skip-git-repo-check", "--sandbox", "workspace-write",
                "--model", model]
        if system:
            args += ["-c", "developer_instructions=" + json.dumps(system, ensure_ascii=False)]
        if harness:
            args += ["-c", "mcp_servers.harness.url=" + json.dumps(mcp_url)]
            disabled = [t.removeprefix("mcp__harness__") for t in disallowed_tools
                        if t.startswith("mcp__harness__")]
            if disabled:
                args += ["-c", "mcp_servers.harness.disabled_tools=" + json.dumps(disabled)]
        # The worker appends a Claude-only chat hook.
        if len(extra) >= 2 and extra[-2] == "--settings" and "UserPromptSubmit" in extra[-1]:
            extra = extra[:-2]
        args.extend(extra)
        if session_id:
            args += ["resume", session_id]
        return args + ["-"]

    def format_user_message(self, text):
        return {"type": "prompt", "text": text}

    def session_not_found(self, error):
        return "no rollout found" in error.lower() or "thread not found" in error.lower()

    def parse_event(self, raw):
        kind = raw.get("type")
        item = raw.get("item") or {}
        if kind == "thread.started":
            self.thread_id = raw["thread_id"]
        elif kind == "item.started":
            if item["type"] == "command_execution":
                return [{"type": "tool_use", "name": "Bash", "input": {"command": item["command"]}}]
            if item["type"] == "mcp_tool_call":
                return [{"type": "tool_use", "name": f"mcp__{item['server']}__{item['tool']}",
                         "input": item.get("arguments") or {}}]
        elif kind == "item.completed" and item["type"] == "agent_message":
            self.answer = item["text"]
        elif kind == "error":
            self.last_error = raw.get("message", "")  # may be a transient retry
        elif kind in ("turn.completed", "turn.failed"):
            usage = raw.get("usage") or {}
            failed = kind == "turn.failed"
            error = (raw.get("error") or {}).get("message") or self.last_error
            tokens = usage.get("input_tokens", 0)
            return [{"type": "usage", "context_tokens": tokens},
                    {"type": "result", "session_id": self.thread_id, "text": self.answer,
                     "is_error": failed, "error": error if failed else "",
                     "input_tokens": tokens, "output_tokens": usage.get("output_tokens", 0),
                     "cost_usd": 0.0}]
        return []

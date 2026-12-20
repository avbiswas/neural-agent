"""Claude Code (`claude`) engine adapter."""
import json
from pathlib import Path

from harness.engines.base import Engine


class ClaudeEngine(Engine):
    name = "claude"
    binary = "claude"
    default_model = "sonnet"
    model_aliases = {
        "fast": "sonnet",
        "sonnet": "sonnet",
        "heavy": "opus",
        "opus": "opus",
    }

    def env(self, base_env: dict, config: dict) -> dict:
        token = config.get("CLAUDE_CODE_OAUTH_TOKEN")
        if not token:
            raise RuntimeError("No CLAUDE_CODE_OAUTH_TOKEN. Run ./setup to add your Claude login")
        return {
            "CLAUDE_CODE_OAUTH_TOKEN": token,
            # The same login, for a `claude` the agent runs itself via bin/claude.
            "AGENT_CLAUDE_LOGIN": token,
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            # Long work goes to jobs (start_job), which the harness watches and reports.
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            "MCP_TOOL_TIMEOUT": "600000",  # let `approve` wait for the person (ms)
        }

    def prepare_home(self, agent_home: Path, workspace: Path, mcp_url: str) -> None:
        """Record workspace trust in ~/.claude.json so Claude Code loads
        agent/.claude/settings.json without a one-time interactive dialog."""
        path = agent_home / ".claude.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        project = data.setdefault("projects", {}).setdefault(str(workspace), {})
        if not project.get("hasTrustDialogAccepted"):
            project["hasTrustDialogAccepted"] = True
            path.write_text(json.dumps(data, indent=2))

    def supports_fork(self) -> bool:
        return True

    def build_command(self, *, session_id: str | None, model: str, tools: str,
                      system: str, harness: bool, fork: bool,
                      disallowed_tools: tuple[str, ...], extra: tuple[str, ...],
                      mcp_url: str) -> list[str]:
        command = [
            "-p", "--input-format", "stream-json",
            "--output-format", "stream-json", "--verbose",
            "--model", model, "--tools", tools,
            "--append-system-prompt", system,
            "--permission-mode", "auto",
        ]
        if harness:
            mcp_cfg = {"mcpServers": {"harness": {"type": "http", "url": mcp_url}}}
            command += ["--mcp-config", json.dumps(mcp_cfg),
                        "--permission-prompt-tool", "mcp__harness__approve"]
        if fork:
            command += ["--fork-session"]
        if disallowed_tools:
            command += ["--disallowedTools", *disallowed_tools]
        command += list(extra)
        if session_id:
            command += ["--resume", session_id]
        return command

    def format_user_message(self, text: str) -> dict:
        return {"type": "user", "message": {"role": "user", "content": text}}

    def parse_event(self, raw: dict) -> list[dict]:
        events = []
        kind = raw.get("type")
        if kind == "assistant":
            message = raw.get("message") or {}
            if message.get("usage"):
                u = message["usage"]
                events.append({
                    "type": "usage",
                    "context_tokens": (u.get("input_tokens", 0)
                                       + u.get("cache_creation_input_tokens", 0)
                                       + u.get("cache_read_input_tokens", 0)
                                       + u.get("output_tokens", 0)),
                })
            for block in message.get("content", []):
                if block.get("type") == "tool_use":
                    events.append({
                        "type": "tool_use",
                        "name": block.get("name", ""),
                        "input": block.get("input") or {},
                    })
        elif kind == "result":
            u = raw.get("usage") or {}
            is_error = bool(raw.get("is_error"))
            error = (raw.get("result") or "; ".join(raw.get("errors", []))) if is_error else ""
            events.append({
                "type": "result",
                "session_id": raw.get("session_id", ""),
                "text": raw.get("result") or "",
                "is_error": is_error,
                "error": error,
                "cost_usd": raw.get("total_cost_usd") or 0.0,
                "input_tokens": (u.get("input_tokens", 0)
                                 + u.get("cache_creation_input_tokens", 0)
                                 + u.get("cache_read_input_tokens", 0)),
                "output_tokens": u.get("output_tokens", 0),
            })
        return events

    def session_not_found(self, error: str) -> bool:
        return "No conversation found" in error

    def known_models(self) -> list[str]:
        return ["sonnet", "opus", "haiku"]

    def health_check(self, agent_home: Path, config: dict) -> dict:
        import shutil
        installed = shutil.which(self.binary) is not None
        has_token = bool(config.get("CLAUDE_CODE_OAUTH_TOKEN"))
        if not installed:
            return {"installed": False, "authenticated": False, "detail": "claude binary not found"}
        return {
            "installed": True,
            "authenticated": has_token,
            "detail": "CLAUDE_CODE_OAUTH_TOKEN set" if has_token else "CLAUDE_CODE_OAUTH_TOKEN not set",
        }

"""Google Antigravity CLI (`agy`) engine adapter.

Uses `agy --input-format stream-json --output-format stream-json --no-server`
so authentication goes through the user's Google AI Pro/Ultra subscription
stored in AGENT_HOME (via `agy login --no-browser`).
"""
import json
from pathlib import Path

from harness.engines.base import Engine


class AgyEngine(Engine):
    name = "agy"
    binary = "agy"
    default_model = "gemini-4-neon-medium"
    model_aliases = {
        "fast": "gemini-4-neon-medium",
        "sonnet": "gemini-4-neon-medium",
        "heavy": "gemini-4-neon-medium",
        "opus": "gemini-4-neon-medium",
        "neon": "gemini-4-neon-medium",
        "neon-low": "gemini-4-neon-low",
        "neon-medium": "gemini-4-neon-medium",
        "neon-high": "gemini-4-neon-high",
        "neon-xhigh": "gemini-4-neon-xhigh",
        "carbon": "gemini-4-carbon-medium",
        "hydrogen": "gemini-4-hydrogen-medium",
    }

    def env(self, base_env: dict, config: dict) -> dict:
        extra = {}
        # Optional overrides if the user explicitly configures them in .env.
        for key in ("AGY_ADC_AUTH", "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_CLOUD_LOCATION"):
            if config.get(key):
                extra[key] = config[key]
        return extra

    def prepare_home(self, agent_home: Path, workspace: Path, mcp_url: str) -> None:
        """Configure agy's global MCP server (Streamable HTTP) and headless
        CLI settings inside AGENT_HOME (~/.gemini/...)."""
        gemini_config = agent_home / ".gemini" / "config"
        gemini_config.mkdir(parents=True, exist_ok=True)
        mcp_path = gemini_config / "mcp_config.json"
        raw_mcp = mcp_path.read_text().strip() if mcp_path.exists() else ""
        mcp_data = json.loads(raw_mcp) if raw_mcp else {}
        servers = mcp_data.setdefault("mcpServers", {})
        if servers.get("harness", {}).get("url") != mcp_url:
            servers["harness"] = {"url": mcp_url}
            mcp_path.write_text(json.dumps(mcp_data, indent=2) + "\n")

        cli_dir = agent_home / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True, exist_ok=True)
        settings_path = cli_dir / "settings.json"
        if not settings_path.exists():
            settings_path.write_text(json.dumps({
                "notifications": False,
                "enableTerminalSandbox": False,
            }, indent=2) + "\n")

    def build_command(self, *, session_id: str | None, model: str, tools: str,
                      system: str, harness: bool, fork: bool,
                      disallowed_tools: tuple[str, ...], extra: tuple[str, ...],
                      mcp_url: str) -> list[str]:
        # --no-server keeps each headless turn self-contained inside the runner
        # container and avoids shared daemon socket conflicts across parallel runs.
        command = [
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--no-server",
            "--model", model,
            "--dangerously-skip-permissions",
        ]
        # Skip Claude-only --settings hooks (e.g. UserPromptSubmit) when passed by harness callers.
        filtered = []
        i = 0
        extra_list = list(extra)
        while i < len(extra_list):
            if extra_list[i] == "--settings" and i + 1 < len(extra_list) and "UserPromptSubmit" in extra_list[i + 1]:
                i += 2
                continue
            filtered.append(extra_list[i])
            i += 1
        command += filtered
        if session_id and not fork:
            command += ["--conversation", session_id]
        return command

    def format_initial_prompt(self, prompt: str, *, session_id: str | None, system: str) -> str:
        """agy has no --append-system-prompt flag and doesn't expand @file in
        AGENTS.md, so inject harness instructions and always-on memory files
        once at the start of a new conversation."""
        if session_id:
            return prompt
        blocks = []
        if system:
            blocks.append(f"<harness_instructions>\n{system}\n</harness_instructions>")
        memory_dir = Path(__file__).parents[2] / "agent" / "memory"
        for name in ("instructions.md", "index.md"):
            path = memory_dir / name
            if path.exists():
                text = path.read_text().strip()
                if text:
                    blocks.append(f"<memory file=\"memory/{name}\">\n{text}\n</memory>")
        if blocks:
            return "\n\n".join(blocks) + "\n\n" + prompt
        return prompt

    def format_user_message(self, text: str) -> dict:
        return {"event": "user", "message": {"content": text}}

    def parse_event(self, raw: dict) -> list[dict]:
        events = []
        kind = raw.get("event")
        if kind == "step_update":
            step = raw.get("step_update") or {}
            usage = step.get("usage")
            if usage:
                events.append({
                    "type": "usage",
                    "context_tokens": (usage.get("input_tokens", 0)
                                       + usage.get("cache_read_tokens", 0)
                                       + usage.get("output_tokens", 0)),
                })
            if step.get("step_type") == "tool" and step.get("state") == "DONE":
                info = step.get("tool_info") or {}
                name = info.get("name") or step.get("tool_name") or ""
                params = info.get("parameters") or {}
                # MCP calls in agy may come through as call_mcp_tool or directly by tool name.
                if name == "call_mcp_tool" and isinstance(params, dict):
                    mcp_tool = (params.get("ToolName") or params.get("tool_name")
                                or params.get("name") or name)
                    mcp_args = (params.get("Arguments") or params.get("arguments")
                                or params.get("args") or params)
                    if isinstance(mcp_args, str):
                        try:
                            mcp_args = json.loads(mcp_args)
                        except ValueError:
                            mcp_args = {"raw": mcp_args}
                    events.append({"type": "tool_use", "name": mcp_tool, "input": mcp_args})
                elif name:
                    events.append({"type": "tool_use", "name": name, "input": params})
        elif kind == "result":
            res = raw.get("result") or {}
            status = res.get("status", "")
            is_error = status != "SUCCESS"
            usage = res.get("usage") or {}
            events.append({
                "type": "result",
                "session_id": res.get("conversation_id", ""),
                "text": (res.get("response") or "").strip(),
                "is_error": is_error,
                "error": res.get("error") or (f"agy finished with status {status}" if is_error else ""),
                "cost_usd": 0.0,
                "input_tokens": usage.get("input_tokens", 0) + usage.get("cache_read_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
            })
        return events

    def session_not_found(self, error: str) -> bool:
        lower = error.lower()
        return "not found" in lower or "unknown conversation" in lower or "no conversation" in lower

    def known_models(self) -> list[str]:
        return [
            "gemini-4-neon-medium",
            "gemini-4-neon-high",
            "gemini-4-neon-xhigh",
            "gemini-4-neon-low",
            "gemini-4-carbon-medium",
            "gemini-4-carbon-high",
            "gemini-4-hydrogen-medium",
            "gemini-pro-orchestrator-neon",
        ]

    def health_check(self, agent_home: Path, config: dict) -> dict:
        import os
        import shutil
        import subprocess
        if shutil.which(self.binary) is None:
            return {"installed": False, "authenticated": False, "detail": "agy binary not found"}
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(agent_home), **self.env({}, config)}
        try:
            res = subprocess.run([self.binary, "login", "--status"], env=env,
                                 capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"installed": True, "authenticated": False, "detail": str(exc)}
        detail = (res.stdout or res.stderr).strip().splitlines()[0] if (res.stdout or res.stderr).strip() else ""
        return {"installed": True, "authenticated": res.returncode == 0, "detail": detail or ("signed in" if res.returncode == 0 else "not signed in")}

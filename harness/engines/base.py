"""Common engine interface for agent CLIs (agy, claude, codex, ...).

Every engine adapter translates between the harness's uniform concepts
(prompt, session_id, model, system instructions, MCP, steering, normalized
stream events) and its own CLI flags, env vars, and NDJSON schema.
"""
from abc import ABC, abstractmethod
from pathlib import Path


class Engine(ABC):
    name: str = ""
    streaming_input = True
    binary: str = ""
    default_model: str = ""
    model_aliases: dict[str, str] = {}

    def resolve_model(self, model: str | None, config: dict) -> str:
        """Map a logical tier ('default', 'sonnet', 'opus', 'heavy') or explicit
        model slug to the concrete model identifier for this engine."""
        if not model or model == "default":
            return config.get(f"{self.name.upper()}_MODEL") or config.get("AGENT_MODEL") or self.default_model
        if model in ("heavy", "opus"):
            override = config.get(f"{self.name.upper()}_HEAVY_MODEL") or config.get("AGENT_HEAVY_MODEL")
            if override:
                return override
        return self.model_aliases.get(model, model)

    def env(self, base_env: dict, config: dict) -> dict:
        """Return engine-specific environment variables (added onto base_env)."""
        return {}

    def prepare_home(self, agent_home: Path, workspace: Path, mcp_url: str) -> None:
        """Idempotent per-turn setup inside the runner (trust, MCP config, etc.)."""

    @abstractmethod
    def build_command(self, *, session_id: str | None, model: str, tools: str,
                      system: str, harness: bool, fork: bool,
                      disallowed_tools: tuple[str, ...], extra: tuple[str, ...],
                      mcp_url: str) -> list[str]:
        """CLI arguments (excluding the binary itself) to launch one run."""

    @abstractmethod
    def format_user_message(self, text: str) -> dict:
        """Serialize one user/steering message for stdin (NDJSON)."""

    def format_initial_prompt(self, prompt: str, *, session_id: str | None, system: str) -> str:
        """Optionally transform the first prompt of a turn (e.g., for engines
        without a CLI flag for appending system instructions)."""
        return prompt

    def supports_fork(self) -> bool:
        """Whether this engine can fork an existing session natively."""
        return False

    @abstractmethod
    def parse_event(self, raw: dict) -> list[dict]:
        """Translate one raw JSON line from stdout into zero or more normalized
        harness events:
          - {"type": "tool_use", "name": str, "input": dict}
          - {"type": "usage", "context_tokens": int}
          - {"type": "result", "session_id": str, "text": str, "is_error": bool,
             "error": str, "input_tokens": int, "output_tokens": int, "cost_usd": float}
        """

    def session_not_found(self, error: str) -> bool:
        """True if an error indicates the resumed session no longer exists."""
        return False

    def known_models(self) -> list[str]:
        """Suggested model slugs for this engine."""
        return sorted(set(self.model_aliases.values()) | ({self.default_model} if self.default_model else set()))

    def health_check(self, agent_home: Path, config: dict) -> dict:
        """Return {'installed': bool, 'authenticated': bool, 'detail': str}."""
        import shutil
        installed = shutil.which(self.binary) is not None
        return {"installed": installed, "authenticated": installed, "detail": "ok" if installed else f"{self.binary} not found"}

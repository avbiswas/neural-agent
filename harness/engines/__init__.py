"""Engine registry and config-driven routing.

Supports selecting an engine globally via AGENT_ENGINE (default: 'agy'), or
per-call via `engine="..."` or a prefixed model spec like:
    'agy:gemini-4-neon-high'
    'claude:opus'

Because every engine plugs into the same Engine interface and runner protocol,
multiple engines can run simultaneously in the same harness.
"""
from harness.engines.agy import AgyEngine
from harness.engines.base import Engine
from harness.engines.claude import ClaudeEngine
from harness.engines.codex import CodexEngine

ENGINES: dict[str, Engine] = {
    "agy": AgyEngine(),
    "codex": CodexEngine(),
    "claude": ClaudeEngine(),
}

DEFAULT_ENGINE = "agy"


def get_engine(name: str | None = None, config: dict | None = None) -> Engine:
    cfg = config or {}
    chosen = (name or cfg.get("AGENT_ENGINE") or DEFAULT_ENGINE).strip().lower()
    if chosen not in ENGINES:
        available = ", ".join(sorted(ENGINES))
        raise ValueError(f"Unknown engine {chosen!r}. Available: {available}")
    # Codex accumulates thread and message events for a single turn.
    return CodexEngine() if chosen == "codex" else ENGINES[chosen]


def resolve_engine_and_model(engine: str | None = None, model: str | None = None,
                             config: dict | None = None) -> tuple[Engine, str]:
    """Resolve (Engine, concrete_model) from explicit args, an optional
    'engine:model' prefix in `model`, and environment/config defaults."""
    cfg = config or {}
    if model and ":" in model:
        prefix, rest = model.split(":", 1)
        if prefix.strip().lower() in ENGINES:
            engine = engine or prefix.strip().lower()
            model = rest.strip() or None
    eng = get_engine(engine, cfg)
    return eng, eng.resolve_model(model, cfg)

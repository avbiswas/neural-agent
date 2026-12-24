import io
import json
import os
import queue
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from harness import agent, registry
from harness.engines import get_engine, resolve_engine_and_model


class CodexTests(unittest.TestCase):
    def test_routing(self):
        with patch.object(agent, "_active_registry", return_value={
            "defaults": registry.CODEX_DEFAULTS, "agents": registry.DEFAULT_REGISTRY["agents"]
        }), patch.object(agent, "load_config", return_value={"CODEX_MODEL": "small", "CODEX_HEAVY_MODEL": "big"}):
            self.assertEqual(agent.resolve_target(role="chat")[1], "small")
            self.assertEqual(agent.resolve_target(role="heavy")[1], "big")
        eng, model = resolve_engine_and_model(model="codex:custom")
        self.assertEqual((eng.name, model), ("codex", "custom"))

    def test_registry(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            registry, "REGISTRY_PATH", Path(directory) / "agents.json"
        ), patch.dict(os.environ, AGENT_ENGINE="codex"):
            self.assertEqual(registry.load_registry()["defaults"], registry.CODEX_DEFAULTS)
            registry.delete_agent("codex")
            registry.set_defaults(registry.CODEX_DEFAULTS)
            self.assertEqual(registry.get_default_agent(), "codex")
            self.assertIn("neon", registry.list_agents())

    def test_resume_args(self):
        args = get_engine("codex").build_command(
            session_id="abc", model="custom", tools="", system="instructions", harness=True,
            fork=False, disallowed_tools=("mcp__harness__start_job",),
            extra=("--settings", "UserPromptSubmit"), mcp_url="http://mcp")
        self.assertEqual(args[-3:], ["resume", "abc", "-"])
        self.assertIn('mcp_servers.harness.disabled_tools=["start_job"]', args)
        self.assertNotIn("--settings", args)

    def test_one_shot(self):
        lines = queue.Queue()
        for event in [
            {"type": "thread.started", "thread_id": "abc"},
            {"type": "error", "message": "Reconnecting"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}},
            {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 2}},
        ]:
            lines.put(json.dumps(event))
        lines.put(None)
        send, claim = Mock(), Mock()
        results, tokens = agent._run_loop("Hello", get_engine("codex"), send, lines,
                                         io.StringIO(), claim, lambda: False, None, 5)
        send.assert_called_once_with("Hello")
        claim.assert_not_called()
        self.assertEqual((results[0]["text"], results[0]["session_id"], tokens), ("OK", "abc", 5))
        failure = get_engine("codex").parse_event({"type": "turn.failed", "error": {"message": "failed"}})[-1]
        self.assertIsNone(failure["session_id"])
        self.assertTrue(failure["is_error"])

    def test_catalog_refresh(self):
        engine = get_engine("codex")
        def response(slug):
            return Mock(stdout=json.dumps({"models": [
                {"slug": slug, "display_name": "Visible", "visibility": "list"},
                {"slug": "hidden", "visibility": "hide"},
            ]}))
        with patch("harness.engines.codex.subprocess.run", side_effect=[
            response("one"), response("two"), OSError()
        ]) as run:
            home = Path("/tmp")
            self.assertEqual(engine.model_catalog(home), {"one": "Visible"})
            engine.model_catalog(home)
            self.assertEqual(run.call_count, 1)
            engine._refresh_at = 0
            self.assertEqual(engine.model_catalog(home), {"two": "Visible"})
            engine._refresh_at = 0
            self.assertEqual(engine.model_catalog(home), {"two": "Visible"})

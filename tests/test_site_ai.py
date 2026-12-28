import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from harness import agent, registry, site_ai
from harness.engines import get_engine
from web import sites


SAMPLE_ROLES = {
    "guesser": {
        "system": "You guess words from clues.",
        "tools": [
            {
                "name": "guess",
                "description": "Your best guess",
                "inputSchema": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            }
        ],
    },
    "host": {
        "system": "You host 20 questions.",
        "tools": [
            {
                "name": "answer",
                "description": "Answer yes or no",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "fact": {"type": "string"},
                        "verdict": {"type": "string", "enum": ["yes", "no"]},
                    },
                    "required": ["fact"],
                },
            },
            {
                "name": "hint",
                "description": "Give a hint",
                "inputSchema": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            },
        ],
    },
}


class SiteAiTests(unittest.TestCase):
    def setUp(self):
        with site_ai.lock:
            for s in list(site_ai.live.values()):
                s.close()
            site_ai.live.clear()

    def tearDown(self):
        with site_ai.lock:
            for s in list(site_ai.live.values()):
                s.close()
            site_ai.live.clear()

    def test_config_discovery_ai_json_and_haiku_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            site_dir = ws / "sites" / "demo"
            site_dir.mkdir(parents=True)
            (site_dir / "haiku.json").write_text(json.dumps(SAMPLE_ROLES))
            with patch.object(site_ai, "WORKSPACE", ws):
                path, spec = site_ai.load_role("demo", "guesser")
                self.assertEqual(path.name, "haiku.json")
                self.assertEqual(spec["tools"][0]["name"], "guess")

                # ai.json takes precedence when both exist
                custom = {"guesser": {**SAMPLE_ROLES["guesser"], "system": "From ai.json"}}
                (site_dir / "ai.json").write_text(json.dumps(custom))
                path2, spec2 = site_ai.load_role("demo", "guesser")
                self.assertEqual(path2.name, "ai.json")
                self.assertEqual(spec2["system"], "From ai.json")

    def test_tools_to_schema_single_and_multi_tool(self):
        s1 = site_ai.tools_to_schema(SAMPLE_ROLES["guesser"]["tools"])
        self.assertEqual(s1["properties"]["tool"]["enum"], ["guess"])
        self.assertFalse(s1["additionalProperties"])
        self.assertFalse(s1["properties"]["args"]["additionalProperties"])
        self.assertEqual(s1["properties"]["args"]["required"], ["text"])

        s2 = site_ai.tools_to_schema(SAMPLE_ROLES["host"]["tools"])
        self.assertEqual(s2["properties"]["tool"]["enum"], ["answer", "hint"])
        self.assertEqual(len(s2["properties"]["args"]["anyOf"]), 2)
        # Missing optional property `verdict` is promoted to required for strict JSON schema
        first_branch = s2["properties"]["args"]["anyOf"][0]
        self.assertEqual(set(first_branch["required"]), {"fact", "verdict"})
        self.assertFalse(first_branch["additionalProperties"])

    def test_parse_tool_reply_variants(self):
        tools = SAMPLE_ROLES["host"]["tools"]
        self.assertEqual(
            site_ai.parse_tool_reply({"tool": "hint", "args": {"text": "yellow"}}, tools),
            {"tool": "hint", "args": {"text": "yellow"}},
        )
        self.assertEqual(
            site_ai.parse_tool_reply('```json\n{"tool": "answer", "args": {"fact": "fruit", "verdict": "yes"}}\n```', tools),
            {"tool": "answer", "args": {"fact": "fruit", "verdict": "yes"}},
        )
        self.assertEqual(
            site_ai.parse_tool_reply('draft text\n{"tool": "hint", "args": {"text": "curved"}}', tools),
            {"tool": "hint", "args": {"text": "curved"}},
        )
        with self.assertRaises(RuntimeError):
            site_ai.parse_tool_reply({"tool": "unknown", "args": {}}, tools)

    def test_registry_site_role_migration_and_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = Path(tmp) / "agents.json"
            # Existing Claude deployment without `site` in saved defaults
            reg_path.write_text(json.dumps({
                "defaults": {
                    "chat": "claude-sonnet",
                    "heavy": "claude-opus",
                    "dream": "claude-opus",
                    "commit": "claude-sonnet",
                    "timer": "claude-sonnet",
                },
                "agents": {
                    "claude-sonnet": {"engine": "claude", "model": "sonnet", "enabled": True},
                    "claude-opus": {"engine": "claude", "model": "opus", "enabled": True},
                    "neon": {"engine": "agy", "model": "gemini-4-neon-medium", "enabled": True},
                },
            }))
            with patch.object(registry, "REGISTRY_PATH", reg_path):
                loaded = registry.load_registry()
                # Must stay on claude-sonnet rather than drifting to agy's `neon`
                self.assertEqual(loaded["defaults"]["site"], "claude-sonnet")

                # If claude-haiku exists in agents.json without explicit `site` default, prefer it
                raw = json.loads(reg_path.read_text())
                raw["agents"]["claude-haiku"] = {"engine": "claude", "model": "haiku", "enabled": True}
                reg_path.write_text(json.dumps(raw))
                self.assertEqual(registry.load_registry()["defaults"]["site"], "claude-haiku")

                # Explicit site default in Admin overrides to any engine
                registry.set_defaults({"site": "neon"})
                self.assertEqual(registry.load_registry()["defaults"]["site"], "neon")

    def test_resolve_site_target_overrides(self):
        reg = {
            "defaults": {**registry.AGY_DEFAULTS, "site": "neon"},
            "agents": registry.DEFAULT_REGISTRY["agents"],
        }
        with patch.object(agent, "_active_registry", return_value=reg), \
             patch.object(agent, "load_config", return_value={"CLAUDE_CODE_OAUTH_TOKEN": "tok"}):
            eng, model, _ = site_ai.resolve_site_target(SAMPLE_ROLES["guesser"], {})
            self.assertEqual((eng.name, model), ("agy", "gemini-4-neon-medium"))

            eng2, model2, _ = site_ai.resolve_site_target(SAMPLE_ROLES["guesser"], {"agent": "claude-haiku"})
            self.assertEqual((eng2.name, model2), ("claude", "haiku"))

            eng3, model3, _ = site_ai.resolve_site_target(
                {**SAMPLE_ROLES["guesser"], "model": "codex:gpt-6.1-sol"}, {}
            )
            self.assertEqual((eng3.name, model3), ("codex", "gpt-6.1-sol"))

    def test_codex_session_two_turns_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append((cmd, kwargs.get("input")))
                if len(calls) == 1:
                    stdout = "\n".join([
                        json.dumps({"type": "thread.started", "thread_id": "t-123"}),
                        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": '{"tool":"guess","args":{"text":"banana"}}'}}),
                        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 4}}),
                    ])
                else:
                    stdout = "\n".join([
                        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": '{"tool":"guess","args":{"text":"lemon"}}'}}),
                        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 4}}),
                    ])
                return MagicMock(returncode=0, stdout=stdout, stderr="")

            with patch.object(site_ai, "HOME", home), \
                 patch.object(site_ai, "agent_env", return_value={"PATH": os.environ["PATH"]}), \
                 patch.object(site_ai.subprocess, "run", side_effect=fake_run):
                sess = site_ai.CodexSiteSession(
                    ("demo", "guesser", "codex", "gpt-6.1-sol"),
                    SAMPLE_ROLES["guesser"], get_engine("codex"), "gpt-6.1-sol", "", None,
                )
                self.assertTrue(sess.schema_file.exists())
                r1 = sess.send("yellow fruit")
                self.assertEqual(r1, {"tool": "guess", "args": {"text": "banana"}})
                self.assertEqual(sess.thread_id, "t-123")
                self.assertIn("--sandbox", calls[0][0])
                self.assertIn("read-only", calls[0][0])
                self.assertIn("--output-schema", calls[0][0])

                r2 = sess.send("sour citrus")
                self.assertEqual(r2, {"tool": "guess", "args": {"text": "lemon"}})
                self.assertEqual(calls[1][0][1:3], ["exec", "resume"])
                self.assertIn("t-123", calls[1][0])

                schema_path = sess.schema_file
                sess.close()
                self.assertFalse(schema_path.exists())

    def test_agy_session_streaming_and_eviction_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fake_proc = MagicMock()
            fake_proc.pid = 999999
            fake_proc.poll.return_value = None
            fake_proc.stdin = io.BytesIO()
            fake_proc.stdout = iter([
                (json.dumps({"event": "result", "result": {
                    "conversation_id": "conv-1", "status": "SUCCESS",
                    "structured_output": {"tool": "guess", "args": {"text": "banana"}},
                }}) + "\n").encode(),
                (json.dumps({"event": "result", "result": {
                    "conversation_id": "conv-1", "status": "SUCCESS",
                    "structured_output": {"tool": "guess", "args": {"text": "lemon"}},
                }}) + "\n").encode(),
            ])

            with patch.object(site_ai, "HOME", home), \
                 patch.object(site_ai, "agent_env", return_value={"PATH": os.environ["PATH"]}), \
                 patch.object(site_ai.subprocess, "Popen", return_value=fake_proc) as popen, \
                 patch.object(site_ai, "_kill_proc"):
                sess = site_ai.AgySiteSession(
                    ("demo", "guesser", "agy", "gemini-4-neon-medium"),
                    SAMPLE_ROLES["guesser"], get_engine("agy"), "gemini-4-neon-medium", "", None,
                )
                cmd = popen.call_args[0][0]
                self.assertIn("--json-schema", cmd)
                self.assertIn("--no-server", cmd)
                self.assertNotIn("--effort", cmd)
                self.assertNotIn("--dangerously-skip-permissions", cmd)

                self.assertEqual(sess.send("yellow fruit"), {"tool": "guess", "args": {"text": "banana"}})
                self.assertEqual(sess.send("sour citrus"), {"tool": "guess", "args": {"text": "lemon"}})

                schema_path = sess.schema_file
                sess.close()
                self.assertFalse(schema_path.exists())

                # Unknown session id after eviction triggers Gone (410 -> client recap)
                with self.assertRaises(site_ai.Gone):
                    site_ai.AgySiteSession(
                        ("demo", "guesser", "agy", "gemini-4-neon-medium"),
                        SAMPLE_ROLES["guesser"], get_engine("agy"), "gemini-4-neon-medium", "",
                        "11111111-1111-1111-1111-111111111111",
                    )

    def test_claude_session_uses_resolved_model_and_site_ai_mcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            home = ws / "home"
            cfg = ws / "ai.json"
            cfg.write_text(json.dumps(SAMPLE_ROLES))
            fake_proc = MagicMock()
            fake_proc.pid = 999998
            fake_proc.poll.return_value = None
            fake_proc.stdin = io.BytesIO()
            fake_proc.stdout = iter([
                (json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "mcp__site_ai__guess", "input": {"text": "apple"}}
                ]}}) + "\n").encode(),
            ])

            with patch.object(site_ai, "HOME", home), \
                 patch.object(site_ai, "agent_env", return_value={"PATH": os.environ["PATH"]}), \
                 patch.object(site_ai.subprocess, "Popen", return_value=fake_proc) as popen, \
                 patch.object(site_ai, "_kill_proc"):
                sess = site_ai.ClaudeSiteSession(
                    ("demo", "guesser", "claude", "sonnet"),
                    cfg, "guesser", SAMPLE_ROLES["guesser"], get_engine("claude"), "sonnet", "", None,
                )
                cmd = popen.call_args[0][0]
                self.assertIn("--model", cmd)
                self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
                self.assertIn("mcp__site_ai__guess", cmd)
                self.assertIn("site_ai_mcp.py", cmd[cmd.index("--mcp-config") + 1])
                self.assertEqual(sess.send("red fruit"), {"tool": "guess", "args": {"text": "apple"}})
                sess.close()

    def test_sites_private_and_endpoint_aliases(self):
        self.assertIn("ai.json", sites.PRIVATE)
        self.assertIn("haiku.json", sites.PRIVATE)
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            site_dir = ws / "demo"
            site_dir.mkdir()
            (site_dir / "haiku.json").write_text(json.dumps(SAMPLE_ROLES))
            sent = []

            class FakeConn:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def sendall(self, data): sent.append(json.loads(data.decode()))
                def makefile(self): return io.StringIO('{"session":"s1","tool":"guess","args":{"text":"ok"}}\n')

            for endpoint in ("/demo/_ai", "/demo/_haiku"):
                body = json.dumps({"role": "guesser", "message": "yellow fruit", "agent": "neon"}).encode()
                handler = sites.Sites.__new__(sites.Sites)
                handler.path = endpoint
                handler.headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
                handler.rfile = io.BytesIO(body)
                replies = []
                handler.reply = lambda b, ct: replies.append((json.loads(b.decode()), ct))
                handler.send_error = lambda code, msg="": replies.append(("err", code, msg))
                with patch.object(sites, "SITES", ws), \
                     patch.object(sites, "MOVES", ws / ".moves.json"), \
                     patch.object(sites.socket, "create_connection", return_value=FakeConn()):
                    self.assertTrue(handler.site_ai())
                self.assertEqual(replies[0][0]["tool"], "guess")
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0]["type"], "site_ai")
            self.assertEqual(sent[0]["agent"], "neon")
            self.assertEqual(sent[1]["type"], "site_ai")


if __name__ == "__main__":
    unittest.main()

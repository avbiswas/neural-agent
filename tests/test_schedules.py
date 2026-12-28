import io
import json
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from harness import db, mcp_server, registry, schedules
from web import admin_page


def _utc_offset(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime(db.DB_TIME)


def _sample_registry():
    return {
        "defaults": {
            "chat": "neon",
            "heavy": "neon-high",
            "dream": "neon",
            "commit": "neon",
            "timer": "neon",
        },
        "agents": {
            "neon": {
                "engine": "agy",
                "model": "gemini-4-neon-medium",
                "description": "Neon",
                "system_prompt": "",
                "extra_args": [],
                "enabled": True,
            },
            "neon-high": {
                "engine": "agy",
                "model": "gemini-4-neon-high",
                "description": "Neon High",
                "system_prompt": "",
                "extra_args": [],
                "enabled": True,
            },
            "claude-opus": {
                "engine": "claude",
                "model": "opus",
                "description": "Opus",
                "system_prompt": "",
                "extra_args": [],
                "enabled": False,
            },
            "claude-sonnet": {
                "engine": "claude",
                "model": "sonnet",
                "description": "Sonnet",
                "system_prompt": "",
                "extra_args": [],
                "enabled": True,
            },
        },
    }


def _sample_status():
    return {
        "runner_ok": True,
        "runner_error": "",
        "engines": {
            "agy": {"installed": True, "authenticated": True, "detail": "signed in"},
            "claude": {"installed": True, "authenticated": False, "detail": "CLAUDE_CODE_OAUTH_TOKEN not set"},
            "codex": {"installed": True, "authenticated": False, "detail": "not signed in"},
        },
        "defaults": _sample_registry()["defaults"],
        "agents": {
            "neon": {"engine": "agy", "model": "gemini-4-neon-medium", "enabled": True, "reachable": True, "detail": "signed in"},
            "neon-high": {"engine": "agy", "model": "gemini-4-neon-high", "enabled": True, "reachable": True, "detail": "signed in"},
            "claude-opus": {"engine": "claude", "model": "opus", "enabled": False, "reachable": False, "detail": "disabled"},
            "claude-sonnet": {"engine": "claude", "model": "sonnet", "enabled": True, "reachable": False, "detail": "CLAUDE_CODE_OAUTH_TOKEN not set"},
        },
    }


class SchedulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "harness.db"
        self.reg_path = Path(self.tmp.name) / "agents.json"
        self.patches = [
            patch.object(db, "DB_PATH", self.db_path),
            patch.object(registry, "REGISTRY_PATH", self.reg_path),
        ]
        for p in self.patches:
            p.start()
        registry.save_registry(_sample_registry())

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _insert_timer(self, prompt, *, cron="0 8 * * *", model="claude-opus", status="pending", due_minutes=60):
        conn = db.connect()
        try:
            row = conn.execute(
                "INSERT INTO timers (prompt, due_at, cron, model, status) VALUES (?, ?, ?, ?, ?) RETURNING id",
                (prompt, _utc_offset(due_minutes), cron, model, status),
            ).fetchone()
            return row["id"]
        finally:
            conn.close()

    def _insert_event(self, text, *, status="done", model="claude-opus", reply=""):
        conn = db.connect()
        try:
            conn.execute(
                "INSERT INTO events (source, text, model, status, reply) VALUES ('timer', ?, ?, ?, ?)",
                (text, model, status, reply),
            )
        finally:
            conn.close()

    def test_health_classification_and_last_run(self):
        t_ok = self._insert_timer("Morning brief", model="neon")
        t_disabled = self._insert_timer("Opus report", model="claude-opus")
        t_legacy = self._insert_timer("Legacy opus", model="opus")
        t_default = self._insert_timer("Dynamic default", model="default")
        t_missing = self._insert_timer("Deleted agent", model="old-agent")
        t_unauth = self._insert_timer("Unauth claude", model="claude-sonnet")
        t_direct_bad = self._insert_timer("Direct claude", model="claude:opus")
        t_overdue = self._insert_timer("Overdue check", model="neon", due_minutes=-30)
        t_dream = self._insert_timer("/dream", cron="0 3 * * *", model="sonnet")
        self._insert_timer("Cancelled job", model="claude-opus", status="cancelled")

        # Add last runs; also make sure #1 and #10 don't collide.
        self._insert_event(f"A schedule you set has fired (timer #{t_ok}, 0 8 * * *): Morning brief", status="done", model="neon")
        self._insert_event(f"A schedule you set has fired (timer #{t_disabled}, 0 8 * * *): Opus report", status="failed", model="claude-opus", reply="subscription cancelled")

        data = schedules.list_schedules(reg=_sample_registry(), status=_sample_status())
        by_id = {item["id"]: item for item in data["schedules"]}

        self.assertEqual(len(by_id), 9)  # cancelled excluded
        self.assertEqual(by_id[t_ok]["health"], "healthy")
        self.assertEqual(by_id[t_ok]["last_run"]["status"], "done")
        self.assertEqual(by_id[t_disabled]["health"], "unhealthy")
        self.assertTrue(any("disabled" in i for i in by_id[t_disabled]["issues"]))
        self.assertTrue(any("subscription cancelled" in i for i in by_id[t_disabled]["issues"]))
        self.assertEqual(by_id[t_legacy]["health"], "warn")
        self.assertEqual(by_id[t_default]["health"], "healthy")
        self.assertEqual(by_id[t_default]["resolved_agent"], "neon")
        self.assertEqual(by_id[t_missing]["health"], "unhealthy")
        self.assertEqual(by_id[t_unauth]["health"], "unhealthy")
        self.assertEqual(by_id[t_direct_bad]["health"], "unhealthy")
        self.assertEqual(by_id[t_overdue]["health"], "warn")
        self.assertTrue(by_id[t_overdue]["overdue"])
        self.assertEqual(by_id[t_dream]["kind"], "system")
        self.assertFalse(by_id[t_dream]["editable"])
        self.assertEqual(by_id[t_dream]["health"], "healthy")
        self.assertEqual(by_id[t_dream]["resolved_agent"], "neon")

        # Reassigning the previously-failed timer clears unhealthy and marks old failure as stale.
        schedules.update_schedule_agent(t_disabled, "neon")
        after = schedules.list_schedules(reg=_sample_registry(), status=_sample_status())
        fixed = {item["id"]: item for item in after["schedules"]}[t_disabled]
        self.assertEqual(fixed["health"], "healthy")
        self.assertTrue(fixed["last_run_stale"])

    def test_individual_and_mass_replacement(self):
        t1 = self._insert_timer("Job 1", model="claude-opus")
        t2 = self._insert_timer("Job 2", model="claude-opus")
        t3 = self._insert_timer("Job 3", model="opus")
        t4 = self._insert_timer("Job 4", model="neon-high")
        t_dream = self._insert_timer("/dream", cron="0 3 * * *", model="sonnet")
        t_cancelled = self._insert_timer("Old", model="claude-opus", status="cancelled")

        # Individual update validation
        with self.assertRaises(ValueError):
            schedules.update_schedule_agent(t1, "claude-opus")  # disabled
        with self.assertRaises(ValueError):
            schedules.update_schedule_agent(t_dream, "neon")  # system
        with self.assertRaises(ValueError):
            schedules.update_schedule_agent(t_cancelled, "neon")  # not pending

        # Mass replace claude-opus -> neon
        moved = schedules.replace_schedule_agents("claude-opus", "neon")
        self.assertEqual(moved, 2)

        # Individual update opus -> default
        schedules.update_schedule_agent(t3, "default")

        conn = db.connect()
        try:
            models = {r["id"]: r["model"] for r in conn.execute("SELECT id, model FROM timers")}
        finally:
            conn.close()
        self.assertEqual(models[t1], "neon")
        self.assertEqual(models[t2], "neon")
        self.assertEqual(models[t3], "default")
        self.assertEqual(models[t4], "neon-high")
        self.assertEqual(models[t_dream], "sonnet")        # untouched
        self.assertEqual(models[t_cancelled], "claude-opus")  # untouched

        # Mass replace '*' -> neon-high moves all editable timers not already neon-high
        moved_all = schedules.replace_schedule_agents("*", "neon-high")
        self.assertEqual(moved_all, 3)

    def test_mcp_new_schedules_default_to_dynamic_timer_role(self):
        res1 = mcp_server.create_schedule("0 9 * * *", "Daily check")
        res2 = mcp_server.create_schedule("0 10 * * *", "Deep check", agent="neon-high")
        res3 = mcp_server.set_followup("Ping me", in_minutes=15)
        self.assertIn("default (neon)", res1)
        self.assertIn("[neon-high]", res2)
        self.assertIn("default (neon)", res3)

        conn = db.connect()
        try:
            rows = {r["prompt"]: r["model"] for r in conn.execute("SELECT prompt, model FROM timers")}
        finally:
            conn.close()
        self.assertEqual(rows["Daily check"], "default")
        self.assertEqual(rows["Deep check"], "neon-high")
        self.assertEqual(rows["Ping me"], "default")

    def _invoke(self, method: str, path: str, body: str = "") -> tuple[int, dict, str]:
        handler = admin_page.Admin.__new__(admin_page.Admin)
        handler.path = path
        handler.request_version = "HTTP/1.1"
        handler.requestline = f"{method} {path} HTTP/1.1"
        handler.command = method
        handler.client_address = ("127.0.0.1", 0)
        raw = body.encode()
        headers = Message()
        headers["Content-Length"] = str(len(raw))
        if method == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        handler.headers = headers
        handler.rfile = io.BytesIO(raw)
        handler.wfile = io.BytesIO()
        handler.log_message = lambda *args, **kwargs: None
        getattr(handler, f"do_{method}")()
        response = handler.wfile.getvalue().decode()
        head, _, payload = response.partition("\r\n\r\n")
        lines = head.split("\r\n")
        status = int(lines[0].split(" ", 2)[1])
        resp_headers = {k.lower(): v for line in lines[1:] if ":" in line for k, v in [line.split(": ", 1)]}
        return status, resp_headers, payload

    def test_admin_http_endpoints_and_forms(self):
        t1 = self._insert_timer("Morning Opus check", model="claude-opus")
        self._insert_timer("Evening Opus check", model="claude-opus")
        self._insert_timer("Keep Neon High", model="neon-high")

        engines_stub = {
            "agy": {"binary": "agy", "default_model": "gemini-4-neon-medium", "aliases": {}, "models": ["gemini-4-neon-medium", "gemini-4-neon-high"]},
            "claude": {"binary": "claude", "default_model": "sonnet", "aliases": {}, "models": ["sonnet", "opus"]},
            "codex": {"binary": "codex", "default_model": "gpt-5", "aliases": {}, "models": ["gpt-5"], "labels": {}},
        }

        with patch.object(admin_page.agent_sdk, "runner_engines", return_value=engines_stub), \
             patch.object(schedules.agent_sdk, "get_status", return_value=_sample_status()):
            status, _, body = self._invoke("GET", "/")
            self.assertEqual(status, 200)
            self.assertIn("Scheduled Jobs (3)", body)
            self.assertIn("Morning Opus check", body)
            self.assertIn("Replace All", body)
            self.assertIn("2 unhealthy", body)

            status, _, raw = self._invoke("GET", "/api/schedules")
            payload = json.loads(raw)
            self.assertEqual(status, 200)
            self.assertEqual(payload["summary"]["unhealthy"], 2)
            self.assertEqual(payload["summary"]["healthy"], 1)

            # Individual update via POST
            form = urllib.parse.urlencode({
                "token": admin_page.FORM_TOKEN,
                "action": "update_schedule",
                "timer_id": str(t1),
                "to_agent": "neon",
            })
            status, headers, _ = self._invoke("POST", "/", form)
            self.assertEqual(status, 303)
            self.assertIn("Updated+scheduled+job+%23", headers["location"])

            # Mass replace remaining claude-opus -> neon
            form = urllib.parse.urlencode({
                "token": admin_page.FORM_TOKEN,
                "action": "replace_schedules",
                "from_agent": "claude-opus",
                "to_agent": "neon",
            })
            status, headers, _ = self._invoke("POST", "/", form)
            self.assertEqual(status, 303)
            self.assertIn("Moved+1+scheduled+job", headers["location"])

            # Verify API now reports all 3 healthy
            status, _, raw = self._invoke("GET", "/api/schedules")
            payload = json.loads(raw)
            self.assertEqual(payload["summary"]["unhealthy"], 0)
            self.assertEqual(payload["summary"]["healthy"], 3)

            # Disabling neon-high warns that 1 scheduled job still references it
            form = urllib.parse.urlencode({
                "token": admin_page.FORM_TOKEN,
                "action": "toggle",
                "name": "neon-high",
            })
            status, headers, _ = self._invoke("POST", "/", form)
            self.assertEqual(status, 303)
            self.assertIn("1+scheduled+job+still+references", headers["location"])

            # Bad token rejected
            status, _, _ = self._invoke("POST", "/", "token=bad&action=replace_schedules")
            self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()

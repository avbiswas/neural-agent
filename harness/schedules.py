"""Inspect and reassign scheduled jobs & follow-ups (`timers` table).

Shared by web/admin_page.py so the user can check whether every scheduled job
resolves to a healthy, enabled, reachable agent, see its last run outcome, and
reassign jobs individually or in bulk.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone

from croniter import croniter

from harness import agent_sdk, registry
from harness.db import DB_TIME, connect
from harness.engines import ENGINES

SYSTEM_PROMPTS = {"/dream": "dream", "/commit": "commit"}
LEGACY_ALIASES = {"sonnet", "opus", "chat", "heavy", "dream", "commit"}
DEFAULT_ALIASES = {"", "default", "timer"}
OVERDUE_GRACE = timedelta(minutes=5)


def _format_local(utc_text: str | None) -> str:
    if not utc_text:
        return ""
    try:
        utc = datetime.strptime(utc_text, DB_TIME).replace(tzinfo=timezone.utc)
        return utc.astimezone().strftime("%a %d %b %H:%M")
    except ValueError:
        return utc_text


def _is_overdue(utc_text: str | None, now: datetime) -> bool:
    if not utc_text:
        return False
    try:
        due = datetime.strptime(utc_text, DB_TIME).replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return now - due > OVERDUE_GRACE


def _last_run(db, timer_id: int, prompt: str) -> dict | None:
    stripped = prompt.strip()
    if stripped in SYSTEM_PROMPTS:
        row = db.execute(
            """SELECT id, status, model, reply, created_at FROM events
               WHERE source = 'timer' AND trim(text) = ?
               ORDER BY id DESC LIMIT 1""",
            (stripped,),
        ).fetchone()
    else:
        row = db.execute(
            """SELECT id, status, model, reply, created_at FROM events
               WHERE source = 'timer' AND (text LIKE ? OR text LIKE ?)
               ORDER BY id DESC LIMIT 1""",
            (f"%(timer #{timer_id},%", f"%(timer #{timer_id})%"),
        ).fetchone()
    if not row:
        return None
    return {
        "event_id": row["id"],
        "status": row["status"],
        "model": (row["model"] or "").strip(),
        "error": (row["reply"] or "").strip() if row["status"] == "failed" else "",
        "created_at": row["created_at"],
        "created_local": _format_local(row["created_at"]),
    }


def _check_agent_reachability(name: str, cfg: dict, status: dict) -> tuple[str, str]:
    """Return (health, detail) for an enabled configured agent."""
    eng = cfg["engine"]
    mod = cfg["model"]
    if not status.get("runner_ok"):
        err = status.get("runner_error") or "unreachable"
        return "warn", f"Runner unreachable ({err})"
    info = (status.get("agents") or {}).get(name)
    if info and not info.get("reachable"):
        return "unhealthy", f"Engine '{eng}' unavailable ({info.get('detail') or 'unknown'})"
    return "healthy", f"{name} ({eng}:{mod})"


def _resolve_timer_health(row, reg: dict, status: dict, last_run: dict | None, now: datetime) -> dict:
    agents = reg.get("agents") or {}
    defaults = reg.get("defaults") or {}
    prompt = row["prompt"]
    stripped = prompt.strip()
    configured = (row["model"] or "").strip()
    cron = row["cron"]
    issues = []

    if stripped in SYSTEM_PROMPTS:
        role = SYSTEM_PROMPTS[stripped]
        kind = "system"
        editable = False
        default_name = defaults.get(role) or defaults.get("chat") or ""
        cfg = agents.get(default_name)
        if not default_name or not cfg:
            config_health = "unhealthy"
            resolved_agent = None
            resolved_label = "unassigned"
            issues.append(f"No configured default agent for '{role}' role")
        elif not cfg.get("enabled", True):
            config_health = "unhealthy"
            resolved_agent = default_name
            resolved_label = f"{default_name} (disabled)"
            issues.append(f"Default '{role}' agent '{default_name}' is disabled")
        else:
            config_health, detail = _check_agent_reachability(default_name, cfg, status)
            resolved_agent = default_name
            resolved_label = f"{default_name} ({cfg['engine']}:{cfg['model']})"
            if config_health != "healthy":
                issues.append(detail)
    else:
        kind = "schedule" if cron else "followup"
        editable = True
        lower = configured.lower()
        resolved_agent = None
        resolved_label = configured or "default"

        if lower in agents:
            cfg = agents[lower]
            resolved_agent = lower
            if not cfg.get("enabled", True):
                config_health = "unhealthy"
                resolved_label = f"{lower} (disabled)"
                issues.append(f"Agent '{lower}' is disabled")
            else:
                config_health, detail = _check_agent_reachability(lower, cfg, status)
                resolved_label = f"{lower} ({cfg['engine']}:{cfg['model']})"
                if config_health != "healthy":
                    issues.append(detail)
        elif lower in DEFAULT_ALIASES or lower in LEGACY_ALIASES:
            default_name = defaults.get("timer") or defaults.get("chat") or ""
            cfg = agents.get(default_name)
            if not default_name or not cfg or not cfg.get("enabled", True):
                config_health = "unhealthy"
                resolved_label = "no enabled timer default"
                issues.append("No enabled default agent for 'timer' role")
            else:
                reach_health, detail = _check_agent_reachability(default_name, cfg, status)
                resolved_agent = default_name
                resolved_label = f"timer default → {default_name} ({cfg['engine']}:{cfg['model']})"
                if reach_health != "healthy":
                    config_health = reach_health
                    issues.append(detail)
                elif lower in LEGACY_ALIASES:
                    config_health = "warn"
                    issues.append(f"Legacy value '{configured}' (falls back to timer default '{default_name}')")
                else:
                    config_health = "healthy"
        elif ":" in configured:
            eng_name, mod = configured.split(":", 1)
            eng_key = eng_name.strip().lower()
            mod_label = mod.strip() or "default"
            if eng_key not in ENGINES:
                config_health = "unhealthy"
                resolved_label = configured
                issues.append(f"Unknown engine '{eng_key}' in '{configured}'")
            elif not status.get("runner_ok"):
                config_health = "warn"
                resolved_label = f"{eng_key}:{mod_label}"
                issues.append(f"Runner unreachable ({status.get('runner_error') or 'unreachable'})")
            else:
                eh = (status.get("engines") or {}).get(eng_key) or {}
                resolved_label = f"{eng_key}:{mod_label}"
                if eh.get("installed") and eh.get("authenticated"):
                    config_health = "healthy"
                else:
                    config_health = "unhealthy"
                    issues.append(f"Engine '{eng_key}' unavailable ({eh.get('detail') or 'unknown'})")
        else:
            config_health = "unhealthy"
            resolved_label = f"{configured} (missing)"
            issues.append(f"Unknown agent '{configured}' (not in configured agents)")

    if cron and not croniter.is_valid(cron):
        config_health = "unhealthy"
        issues.append(f"Invalid cron expression '{cron}'")

    overdue = _is_overdue(row["due_at"], now)
    if overdue:
        issues.append("Overdue — check that scheduler is running")

    last_run_stale = False
    if last_run and last_run["status"] == "failed":
        if kind == "system" or last_run["model"].lower() == configured.lower():
            err_preview = last_run["error"][:180] if last_run["error"] else "unknown error"
            issues.append(f"Last run failed: {err_preview}")
            if config_health != "unhealthy":
                config_health = "unhealthy"
        else:
            last_run_stale = True

    if config_health == "healthy" and overdue:
        health = "warn"
    else:
        health = config_health

    return {
        "id": row["id"],
        "kind": kind,
        "editable": editable,
        "prompt": prompt,
        "cron": cron or "",
        "due_at": row["due_at"],
        "due_local": _format_local(row["due_at"]),
        "overdue": overdue,
        "configured": configured,
        "role": SYSTEM_PROMPTS.get(stripped, "timer"),
        "resolved_agent": resolved_agent,
        "resolved_label": resolved_label,
        "health": health,
        "issues": issues,
        "last_run": last_run,
        "last_run_stale": last_run_stale,
    }


def list_schedules(reg: dict | None = None, status: dict | None = None) -> dict:
    """Return all active (pending) scheduled jobs & follow-ups with health info."""
    reg = reg if reg is not None else registry.load_registry()
    status = status if status is not None else agent_sdk.get_status()
    now = datetime.now(timezone.utc)

    with closing(connect()) as db:
        rows = db.execute(
            """SELECT id, prompt, due_at, cron, model, status, created_at
               FROM timers
               WHERE status = 'pending'
               ORDER BY CASE WHEN trim(prompt) IN ('/dream', '/commit') THEN 1 ELSE 0 END,
                        CASE WHEN cron IS NOT NULL THEN 0 ELSE 1 END,
                        due_at, id"""
        ).fetchall()
        items = [
            _resolve_timer_health(row, reg, status, _last_run(db, row["id"], row["prompt"]), now)
            for row in rows
        ]

    counts = {"healthy": 0, "warn": 0, "unhealthy": 0}
    source_counts: dict[str, int] = {}
    editable_total = 0
    for item in items:
        counts[item["health"]] += 1
        if item["editable"]:
            editable_total += 1
            key = (item["configured"] or "default").lower()
            source_counts[key] = source_counts.get(key, 0) + 1

    # Put sources that have unhealthy/warning jobs first so broken agents stand out.
    severity = {}
    rank = {"unhealthy": 0, "warn": 1, "healthy": 2}
    for item in items:
        if item["editable"]:
            key = (item["configured"] or "default").lower()
            severity[key] = min(severity.get(key, 2), rank[item["health"]])
    sources = [
        {"value": key, "count": source_counts[key]}
        for key in sorted(source_counts, key=lambda k: (severity[k], k))
    ]

    return {
        "schedules": items,
        "summary": {
            "total": len(items),
            "editable": editable_total,
            **counts,
        },
        "sources": sources,
    }


def _validate_target(target: str, reg: dict | None = None) -> str:
    clean = (target or "").strip().lower()
    if not clean:
        raise ValueError("Choose a target agent.")
    if clean == "default":
        return "default"
    reg = reg if reg is not None else registry.load_registry()
    cfg = (reg.get("agents") or {}).get(clean)
    if not cfg:
        raise ValueError(f"Unknown agent '{clean}'.")
    if not cfg.get("enabled", True):
        raise ValueError(f"Agent '{clean}' is disabled. Enable it first or choose another agent.")
    return clean


def update_schedule_agent(timer_id: int, target: str, reg: dict | None = None) -> bool:
    """Reassign a single active non-system timer to `target` ('default' or an enabled agent)."""
    clean_target = _validate_target(target, reg)
    with closing(connect()) as db:
        row = db.execute(
            "SELECT id, prompt, status FROM timers WHERE id = ?",
            (timer_id,),
        ).fetchone()
        if not row or row["status"] != "pending":
            raise ValueError(f"No active scheduled job #{timer_id}.")
        if row["prompt"].strip() in SYSTEM_PROMPTS:
            role = SYSTEM_PROMPTS[row["prompt"].strip()]
            raise ValueError(f"'{row['prompt'].strip()}' follows the '{role}' role default above.")
        db.execute("UPDATE timers SET model = ? WHERE id = ?", (clean_target, timer_id))
    return True


def replace_schedule_agents(from_agent: str, to_agent: str, reg: dict | None = None) -> int:
    """Mass-reassign active non-system timers from `from_agent` (or '*' for all) to `to_agent`."""
    source = (from_agent or "").strip()
    if not source:
        raise ValueError("Choose which agent to replace.")
    clean_target = _validate_target(to_agent, reg)

    with closing(connect()) as db:
        if source == "*":
            cur = db.execute(
                """UPDATE timers SET model = ?
                   WHERE status = 'pending'
                     AND trim(prompt) NOT IN ('/dream', '/commit')
                     AND lower(trim(model)) != ?""",
                (clean_target, clean_target),
            )
            return cur.rowcount
        if source.lower() == clean_target:
            return 0
        if source.lower() == "default":
            cur = db.execute(
                """UPDATE timers SET model = ?
                   WHERE status = 'pending'
                     AND trim(prompt) NOT IN ('/dream', '/commit')
                     AND lower(trim(coalesce(model, ''))) IN ('', 'default')""",
                (clean_target,),
            )
            return cur.rowcount
        cur = db.execute(
            """UPDATE timers SET model = ?
               WHERE status = 'pending'
                 AND trim(prompt) NOT IN ('/dream', '/commit')
                 AND lower(trim(model)) = ?""",
            (clean_target, source.lower()),
        )
        return cur.rowcount


def count_schedules_using(agent_name: str) -> int:
    """Count active non-system timers explicitly referencing `agent_name`."""
    slug = (agent_name or "").strip().lower()
    if not slug:
        return 0
    with closing(connect()) as db:
        row = db.execute(
            """SELECT count(*) FROM timers
               WHERE status = 'pending'
                 AND trim(prompt) NOT IN ('/dream', '/commit')
                 AND lower(trim(model)) = ?""",
            (slug,),
        ).fetchone()
    return int(row[0]) if row else 0

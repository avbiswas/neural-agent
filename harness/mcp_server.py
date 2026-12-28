"""The harness's MCP server: tools that let the agent act on the harness itself.
A service of its own: the agent reaches it over HTTP (see mcp_config in
agent.py), and only this side touches the database.

    send_message                            talk to the person mid-turn
    set_followup / create_schedule           wake yourself up later, once or repeatedly
    list_timers / cancel_timer               see and cancel both
    start_job / list_jobs / job_status       hand off long work to its own session, and watch it
    message_job / cancel_job                 steer a running job, or stop it
    check_for_update / request_update        update the harness itself (bin/update)
    approve                                  Claude Code asks it before anything not allowed
"""
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

from croniter import croniter
from mcp.server.mcpserver import MCPServer
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse

from harness import agent_sdk, jobs, registry, updates
from harness.agent import run_agent
from harness.db import DB_TIME, connect, last_channel, next_run

server = MCPServer("harness")
MAX_SCHEDULES = 10                       # so a confused agent can't flood its own inbox
APPROVAL_TIMEOUT = 300                   # seconds to wait for the person before saying no


def local(utc_text):
    """'2026-11-26 18:00:00' (UTC, from the db) -> 'Thu 26 Nov 19:00' in local time."""
    utc = datetime.strptime(utc_text, DB_TIME).replace(tzinfo=timezone.utc)
    return utc.astimezone().strftime("%a %d %b %H:%M")


@server.tool()
def send_message(text: str) -> str:
    """Send the person a chat message right now, in the middle of your turn.
    Your final message is delivered anyway, so don't use this to repeat it.
    Use it sparingly: e.g. a short heads-up before a task that will take a while."""
    db = connect()
    db.execute("INSERT INTO outbox (channel, text) VALUES (?, ?)", (last_channel(db), text))
    return "sent"


@server.tool()
def list_agents() -> str:
    """List all enabled agents you can delegate work to (via ask_agent,
    set_followup, or create_schedule), along with the current default agent
    for each role."""
    reg = registry.load_registry()
    enabled = {k: v for k, v in reg["agents"].items() if v.get("enabled", True)}
    if not enabled:
        return "No enabled agents configured."
    lines = ["Available agents:"]
    for name, cfg in enabled.items():
        desc = f" — {cfg['description']}" if cfg.get("description") else ""
        lines.append(f"- {name} ({cfg['engine']}:{cfg['model']}){desc}")
    defaults = ", ".join(f"{role}={target}" for role, target in reg["defaults"].items() if target)
    if defaults:
        lines.append(f"Defaults: {defaults}")
    return "\n".join(lines)


@server.tool()
def list_engines() -> str:
    """List available agent engines (e.g. agy, claude), their default models,
    aliases, and known model slugs."""
    lines = ["Available engines:"]
    for name, info in agent_sdk.get_engines().items():
        lines.append(f"- {name} (default: {info['default_model']}; models: {', '.join(info['models'])})")
    return "\n".join(lines)


@server.tool()
def agent_status() -> str:
    """Check live reachability and authentication status for the runner, every
    engine, and every configured agent."""
    st = agent_sdk.get_status()
    lines = [f"Runner: {'reachable' if st['runner_ok'] else 'unreachable (' + st['runner_error'] + ')'}"]
    for name, info in st["agents"].items():
        state = "reachable" if info["reachable"] else "unavailable"
        lines.append(f"- {name} ({info['engine']}:{info['model']}): {state} ({info['detail']})")
    defaults = ", ".join(f"{r}={t}" for r, t in st["defaults"].items() if t)
    if defaults:
        lines.append(f"Defaults: {defaults}")
    return "\n".join(lines)


@server.tool()
async def ask_agent(agent: str, prompt: str, background: bool = False) -> str:
    """Delegate a task to another configured agent by name (call list_agents
    first to see available agents).
    - background=False (default): runs the agent now and returns its response.
    - background=True: queues an internal background job that runs asynchronously
      in the worker; tell the target agent in `prompt` to use send_message if it
      should notify the person when done."""
    profile = registry.get_agent(agent)
    if not profile or not profile.get("enabled", True):
        available = ", ".join(sorted(registry.list_agents())) or "none"
        return f"error: unknown or disabled agent {agent!r}. Available: {available}"
    if background:
        job = connect().execute(
            "INSERT INTO events (source, text, model) VALUES ('delegation', ?, ?) RETURNING id",
            (prompt, agent.strip().lower()),
        ).fetchone()
        return f"queued internal job #{job['id']} for agent '{agent.strip().lower()}'"
    try:
        result = await asyncio.to_thread(run_agent, prompt, agent_name=agent.strip().lower())
    except Exception as error:
        return f"error running agent '{agent}': {error}"
    return result["text"] or "(agent finished with no text response)"


@server.tool()
def set_followup(prompt: str, in_minutes: float | None = None, at: str | None = None,
                 model: str = "", agent: str = "") -> str:
    """Wake yourself (or a specific agent) up later. When the timer fires, a new
    session starts with `prompt` as its task, remembering nothing of this
    conversation: write the prompt so it makes sense on its own. Give either
    in_minutes, or at as a local time like '2026-11-26 18:00'.
    Pass `agent` (a name from list_agents) or `model` (an agent name or
    'engine:model' spec); leave blank for the default timer agent."""
    target = (agent or model or "").strip() or "default"
    if at:
        due = datetime.fromisoformat(at).astimezone(timezone.utc)  # naive = local time
    elif in_minutes is not None:
        due = datetime.now(timezone.utc) + timedelta(minutes=in_minutes)
    else:
        return "error: give in_minutes or at"
    if due < datetime.now(timezone.utc):
        return "error: that time has already passed"
    timer = connect().execute("INSERT INTO timers (prompt, due_at, model) VALUES (?, ?, ?) RETURNING *",
                              (prompt, due.strftime(DB_TIME), target)).fetchone()
    effective = registry.get_default_agent("timer") or "default"
    label = f"default ({effective})" if target == "default" and effective != "default" else target
    return f"timer #{timer['id']} set for {local(timer['due_at'])} [{label}]"


@server.tool()
def create_schedule(cron: str, prompt: str, model: str = "", agent: str = "") -> str:
    """Run `prompt` repeatedly, on a cron schedule in the person's local time,
    e.g. '0 8 * * *' for every day at 8:00, '0 9 * * 1' for Mondays at 9:00.
    Each run is a new session that remembers nothing else, so write the prompt
    to stand on its own. Runs are silent unless it uses send_message.
    Pass `agent` (a name from list_agents) or `model` (an agent name or
    'engine:model' spec); leave blank for the default timer agent."""
    target = (agent or model or "").strip() or "default"
    if not croniter.is_valid(cron):
        return f"error: {cron!r} is not a valid cron expression"
    db = connect()
    count = db.execute("SELECT count(*) FROM timers WHERE cron IS NOT NULL AND status = 'pending'").fetchone()[0]
    if count >= MAX_SCHEDULES:
        return f"error: already {count} schedules. Cancel one first (list_timers)."
    timer = db.execute("INSERT INTO timers (prompt, due_at, cron, model) VALUES (?, ?, ?, ?) RETURNING *",
                       (prompt, next_run(cron), cron, target)).fetchone()
    effective = registry.get_default_agent("timer") or "default"
    label = f"default ({effective})" if target == "default" and effective != "default" else target
    return f"schedule #{timer['id']} set ({cron}), first run {local(timer['due_at'])} [{label}]"


@server.tool()
def list_timers() -> str:
    """List your pending follow-ups and schedules, with when each runs next."""
    timers = connect().execute("SELECT * FROM timers WHERE status = 'pending' ORDER BY due_at")
    return "\n".join(f"#{t['id']} next {local(t['due_at'])}" + (f" (repeats: {t['cron']})" if t["cron"] else "")
                     + f" [{t['model']}]: {t['prompt']}" for t in timers) or "no timers"


@server.tool()
def cancel_timer(timer_id: int) -> str:
    """Cancel a follow-up that hasn't fired yet, or stop a schedule."""
    cancelled = connect().execute("""UPDATE timers SET status = 'cancelled'
                                     WHERE id = ? AND status = 'pending'""", (timer_id,)).rowcount
    return f"timer #{timer_id} cancelled" if cancelled else f"no pending timer #{timer_id}"


@server.tool()
def start_job(title: str, brief: str, model: str = "", agent: str = "", time_limit: int = 30) -> str:
    """Hand long work to a job: a separate session, with your tools and
    permissions (but it can't start jobs), that runs while you stay free for the
    person. It doesn't see this chat, so the brief must stand on its own: the
    goal, what the person said, links, constraints, what "done" looks like, and
    a budget ("test on the smallest run that proves it works"). title: a few
    words, for lists. Pass `agent` (a name from list_agents) or `model` (leave
    blank for the default heavy agent). time_limit: minutes before it's stopped
    (default 30, at most 120). You're woken when it finishes or fails, and every
    10 minutes while it runs."""
    target = (agent or model or "").strip() or (registry.get_default_agent("heavy") or "opus")
    if not 1 <= time_limit <= jobs.MAX_TIME_LIMIT:
        return f"error: time_limit is 1 to {jobs.MAX_TIME_LIMIT} minutes"
    db = connect()
    job = db.execute("INSERT INTO jobs (title, brief, model, time_limit) VALUES (?, ?, ?, ?) RETURNING id",
                     (title, brief, target, time_limit)).fetchone()
    running = db.execute("SELECT count(*) FROM jobs WHERE status = 'running'").fetchone()[0]
    queued = f" It waits for a free slot ({running} running, at most {jobs.MAX_RUNNING})." \
        if running >= jobs.MAX_RUNNING else ""
    return f"job #{job['id']} started ({target}, {time_limit} min).{queued}"


@server.tool()
def list_jobs() -> str:
    """Your jobs: the ones running or waiting, then the last few that ended."""
    db = connect()
    rows = jobs.active(db) + db.execute("""SELECT * FROM jobs WHERE status NOT IN ('pending', 'running')
                                           ORDER BY id DESC LIMIT 8""").fetchall()
    return "\n".join(jobs.line(j) for j in rows) or "no jobs"


@server.tool()
def job_status(job_id: int, lines: int = 40) -> str:
    """One job: its state, how long it has run, its brief, its result if it's
    over, and the last `lines` lines of its log (each step it took)."""
    return jobs.status(connect(), job_id, max(1, min(lines, 400)))


@server.tool()
def message_job(job_id: int, text: str) -> str:
    """Send a running job a message: a correction, more detail, "wrap up now".
    It reads it at its next step."""
    db = connect()
    job = db.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None or job["status"] not in ("pending", "running"):
        return f"job #{job_id} isn't running"
    db.execute("INSERT INTO job_messages (job_id, text) VALUES (?, ?)",
               (job_id, f"[Job #{job_id}, from the assistant] {text}"))
    return f"sent to job #{job_id}"


@server.tool()
def cancel_job(job_id: int) -> str:
    """Stop a job that's running or waiting. What it already wrote stays."""
    db = connect()
    if db.execute("UPDATE jobs SET status = 'cancelled', ended_at = CURRENT_TIMESTAMP, result = 'cancelled' "
                  "WHERE id = ? AND status = 'pending'", (job_id,)).rowcount:
        return f"job #{job_id} cancelled before it started"
    if db.execute("UPDATE jobs SET cancel = 1 WHERE id = ? AND status = 'running'", (job_id,)).rowcount:
        return f"job #{job_id} is being stopped"
    return f"job #{job_id} isn't running"


@server.custom_route("/jobs", methods=["GET"])
async def jobs_page(request):
    """What's running, as plain text, for the hook (agent/.claude/hooks/jobs.py).
    In a thread: sqlite blocks, and this server's other tools (approve) must keep going."""
    return PlainTextResponse(await run_in_threadpool(lambda: jobs.overview(connect())))


@server.tool()
def check_for_update() -> str:
    """Check whether a newer version of you (the harness) is on GitHub, with
    its release notes (the new commits). See the updating skill."""
    try:
        info = updates.check()
    except updates.Unknown as error:
        return f"Can't tell: {error}."
    if not info["commits"]:
        try:
            last = updates.check("previous", "version")
        except updates.Unknown:
            return f"Up to date ({info['installed'][:7]})."
        return (f"Up to date ({info['installed'][:7]}). The last update brought (for you to explain, "
                f"not to show):\n\n{updates.notes(last)}")
    return (f"{len(info['commits'])} update(s) available ({info['installed'][:7]} -> {info['latest'][:7]}). "
            f"Release notes, newest first (for you to explain, not to show):\n\n{updates.notes(info)}")


@server.tool()
def request_update() -> str:
    """Update yourself to the latest version on GitHub. Only after the person
    said yes (see the updating skill). A job on their computer pulls the code and restarts every
    service, which ends this turn too; they get a chat message when it's done.
    Tell them that in a sentence, and don't do anything else after this."""
    if not (updates.UPDATES / ".installed").exists():
        return ("error: this install can't update itself. Tell the person to run bin/update "
                "(or bin/install-updater, so you can do it next time) on their computer.")
    try:
        (updates.UPDATES / "requested").write_text(datetime.now(timezone.utc).isoformat())
    except OSError as error:
        return f"error: couldn't ask for the update ({error})"
    return "Update requested: it starts within seconds. The person gets a message when it's done."


def describe(tool_name, tool_input):
    """What the agent wants to do, in a form a person can judge quickly."""
    if tool_name == "Bash":
        why = f"\n\n({tool_input['description']})" if tool_input.get("description") else ""
        return f"run a command:\n\n{tool_input['command']}{why}"
    return f"use {tool_name}:\n\n{json.dumps(tool_input, indent=1)[:1500]}"


@server.tool()
async def approve(tool_name: str, input: dict, tool_use_id: str | None = None) -> dict:
    """The harness's permission check. Claude Code calls this itself whenever
    you try something that isn't allowed by default; don't call it yourself."""
    # Claude Code waits on this call (--permission-prompt-tool in agent.py).
    # We ask the person through their channel, and wait for their answer.
    db = connect()
    approval = db.execute("INSERT INTO approvals (channel, request) VALUES (?, ?) RETURNING id",
                          (last_channel(db), describe(tool_name, input))).fetchone()
    for _ in range(APPROVAL_TIMEOUT):
        await asyncio.sleep(1)  # async, so other tool calls (send_message...) keep working
        status = db.execute("SELECT status FROM approvals WHERE id = ?", (approval["id"],)).fetchone()["status"]
        if status != "pending":
            break
    else:
        db.execute("UPDATE approvals SET status = 'expired' WHERE id = ?", (approval["id"],))
        status = "expired"
    if status == "approved":
        return {"behavior": "allow", "updatedInput": input}
    reason = "The person said no." if status == "denied" else "The person didn't answer in time."
    return {"behavior": "deny", "message": reason}


if __name__ == "__main__":
    # 0.0.0.0 in Docker, so the runner container can reach it (never published to the host).
    server.run("streamable-http", host=os.environ.get("MCP_HOST", "127.0.0.1"), port=8001)

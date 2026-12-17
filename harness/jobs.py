"""Jobs: long work the chat hands off with start_job (mcp_server.py). The worker
runs them (worker.py), each in its own session, and writes what they do to
data/jobs/<id>.log. This module only describes them, the same way everywhere:
the job tools, the hook that tells the agent what's running, the 10-minute check.
"""
from datetime import datetime, timezone

from harness.db import DB_TIME, JOB_LOGS

MAX_RUNNING = 3        # jobs at once; more wait their turn
MAX_TIME_LIMIT = 120   # minutes
CHECK_EVERY = 10       # minutes: while jobs run, the chat is woken this often


def minutes_since(db_time):
    then = datetime.strptime(db_time, DB_TIME).replace(tzinfo=timezone.utc)
    return int((datetime.now(timezone.utc) - then).total_seconds() // 60)


def last_activity(job):
    """Minutes since the job's log last changed, or None."""
    path = JOB_LOGS / f"{job['id']}.log"
    if not path.exists():
        return None
    return int((datetime.now().timestamp() - path.stat().st_mtime) // 60)


def line(job):
    """One line: '#4 running 12/30 min [opus] Reels swarm (last step 1 min ago)'."""
    text = f"#{job['id']} {job['status']}"
    if job["status"] == "running" and job["started_at"]:
        text += f" {minutes_since(job['started_at'])}/{job['time_limit']} min"
        quiet = last_activity(job)
        if quiet is not None:
            text += f", last step {quiet} min ago"
    elif job["status"] == "pending":
        text += f" (waiting for a free slot, limit {job['time_limit']} min)"
    elif job["ended_at"]:
        text += f" {minutes_since(job['ended_at'])} min ago"
    if job["cost_usd"]:
        text += f", ${job['cost_usd']:.2f}"
    return f"{text} [{job['model']}] {job['title']}"


def active(db):
    return db.execute("SELECT * FROM jobs WHERE status IN ('pending', 'running') ORDER BY id").fetchall()


def overview(db):
    """What's running now, for the hook and the 10-minute check. Empty if nothing."""
    jobs = active(db)
    if not jobs:
        return ""
    return ("[Jobs running now (from the harness). job_status <id> shows one's log; "
            "message_job steers it, cancel_job stops it.]\n" + "\n".join(line(j) for j in jobs))


def log_tail(job_id, lines=40):
    path = JOB_LOGS / f"{job_id}.log"
    if not path.exists():
        return "(no log yet)"
    return "\n".join(path.read_text(errors="replace").splitlines()[-lines:]) or "(log is empty)"


def status(db, job_id, lines=40):
    """job_status: the job, its brief's start, its result if over, and its log."""
    job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        return f"no job #{job_id}"
    parts = [line(job), f"Brief: {' '.join(job['brief'].split())[:300]}"]
    if job["result"]:
        parts.append(f"{'Result' if job['status'] == 'done' else 'Why it ended'}:\n{job['result']}")
    parts.append(f"Log (last {lines} lines):\n{log_tail(job_id, lines)}")
    return "\n\n".join(parts)

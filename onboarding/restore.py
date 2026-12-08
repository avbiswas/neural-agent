"""Bring an agent back from its GitHub backups, say on a new server: its
workspace (memory, notes, sites, scripts) and the conversation log. ./setup
offers this when the repos you chose already hold backups and this copy hasn't
started its own. That includes the schedules (from schedules.json, which the
hourly backup writes). Not in the backups, so not brought back: one-off timers,
sessions, files you sent (uploads/) and your saved secrets.
"""
import json
import os
import subprocess
import time
import urllib.error

from croniter import croniter

from harness import agent, db, github, history

# Setup runs as root and the folders belong to the agent's user: let git in.
os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="safe.directory", GIT_CONFIG_VALUE_0="*")

# These come with the code, and updates change them: keep the code's copy.
CODE_FILES = ["CLAUDE.md", ".claude", "AGENTS.md", ".agents"]


def last_backup(app, repo):
    """The date of the repo's latest backup; None if it's empty or the app can't reach it."""
    try:
        commits = github.api("GET", f"/repos/{app['owner']}/{repo}/commits?per_page=1", github.token(app, [repo]))
    except urllib.error.HTTPError:  # 409: an empty repo. 404, 422: not given to the app.
        return None
    return commits[0]["commit"]["committer"]["date"][:10] if commits else None


def has_main(git):
    return git("rev-parse", "-q", "--verify", "main").returncode == 0


def found(app, repos=None):
    """{"workspace": date, "history": date}: the backups this copy could restore
    from these (workspace, chat log) repos, or the ones chosen."""
    backups = {}
    for kind, repo, git in zip(["workspace", "history"], repos or github.pick_repos(app), [agent.git, history.git]):
        if repo and not has_main(git) and (date := last_backup(app, repo)):
            backups[kind] = date
    return backups


def fetch(app, repo, git):
    """Make the repo's main this (empty) repo's main, files and all."""
    url = f"https://x-access-token:{github.token(app, [repo], {'contents': 'read'})}@github.com/{app['owner']}/{repo}.git"
    return (git("fetch", "-q", "--update-head-ok", url, "+main:main").returncode == 0
            and git("reset", "-q", "main").returncode == 0)


def restore_schedules():
    """Put the backed-up schedules back in harness.db. Returns how many."""
    path = agent.WORKSPACE / "schedules.json"
    if not path.exists():
        return 0
    connection = db.connect()
    have = {(row["cron"], row["prompt"]) for row in connection.execute(
        "SELECT cron, prompt FROM timers WHERE cron IS NOT NULL AND status = 'pending'")}
    added = 0
    for schedule in json.loads(path.read_text()):
        if croniter.is_valid(schedule["cron"]) and (schedule["cron"], schedule["prompt"]) not in have:
            connection.execute("INSERT INTO timers (prompt, due_at, cron, model) VALUES (?, ?, ?, ?)",
                               (schedule["prompt"], db.next_run(schedule["cron"]), schedule["cron"],
                                schedule.get("model", "sonnet")))
            added += 1
    return added


def restore(app, tz=None, kinds=("workspace", "history")):
    """Bring back what found() finds, of these kinds. tz: the person's
    timezone, which the schedules run in. Returns what happened, one line each."""
    if tz:  # setup's own clock may not be in it yet
        os.environ["TZ"] = tz
        time.tzset()
    backups, (workspace, chats) = found(app), github.pick_repos(app)
    backups = {kind: date for kind, date in backups.items() if kind in kinds}
    report = []
    if "workspace" in backups:
        agent.prepare_repo()
        if fetch(app, workspace, agent.git):
            agent.git("checkout", "--", ".", *[f":(exclude){path}" for path in CODE_FILES])
            report.append(f"✓ Restored the agent's memory and files from {workspace} ({backups['workspace']}).")
            if count := restore_schedules():
                report.append(f"✓ Restored {count} schedule{'s' if count != 1 else ''}.")
        else:
            report.append(f"✗ Couldn't restore from {workspace}.")
    if "history" in backups:
        history.prepare_repo()
        if fetch(app, chats, history.git):
            history.git("checkout", "--", ".")
            report.append(f"✓ Restored your conversations from {chats} ({backups['history']}).")
        else:
            report.append(f"✗ Couldn't restore from {chats}.")
    if os.getuid() == 0:  # setup runs as root: hand everything to the agent's user
        paths = [agent.WORKSPACE, agent.WORKSPACE_GIT, history.HISTORY, *db.DB_PATH.parent.glob("harness.db*")]
        subprocess.run(["chown", "-R", "1000:1000", *map(str, paths)])
    return report

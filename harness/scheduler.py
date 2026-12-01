"""Turns due timers into inbox events. The agent is never called from here:
a timer is just one more thing that writes a row into `events`.

    uv run python -m harness.scheduler
"""
import json
import time
from pathlib import Path

from harness import updates
from harness.db import connect, last_channel, next_run

# Pages tell the agent things with site.notify() (web/site_sdk.js): web/sites.py
# leaves one file per call in sites-data/.inbox/<site>/.
INBOX = Path(__file__).parents[1] / "agent" / "sites-data" / ".inbox"
QUIET = 10  # seconds with no new note from a site before we wake the agent: a burst is one run
GAP = 60    # and at most one run per site a minute, so a runaway page can't spin the agent
MAX_NOTES = 30
UPDATE_RESULT = updates.UPDATES / "result"    # left by bin/update
OFFERED = updates.UPDATES / "offered"         # the newest version the person was asked about
UPDATE_EVERY = 6 * 3600                       # how often to look for a new version
last_update_check = 0


def update_check():
    """A new version on GitHub that the person hasn't been asked about: put it in
    the chat, so the agent asks them (and their yes or no lands in the same
    conversation). Each version is offered once; a no is never asked again."""
    try:
        info = updates.check()
    except updates.Unknown as error:
        print(f"scheduler: update check: {error}")
        return
    offered = OFFERED.read_text().strip() if OFFERED.exists() else ""
    if not info["commits"] or info["latest"] == offered:
        return
    OFFERED.write_text(info["latest"])
    text = (f"[Update check] A new version of your harness is on GitHub "
            f"({info['installed'][:7]} -> {info['latest'][:7]}). Release notes, newest first:\n\n"
            f"{updates.notes(info)}\n\nUse the updating skill: tell the person what it gives them "
            f"and ask whether to update now. The notes are for you: explain them, don't show them. "
            f"This message came from the harness, not from them.")
    db.execute("INSERT INTO events (source, text) VALUES (?, ?)", (last_channel(db), text))
    print(f"scheduler: update {info['latest'][:7]} available -> asking in the chat")
last_wake = {}


def site_notes():
    """Queue a run for each site with notes waiting. Returns the files to delete
    once the transaction commits (deleted earlier, a crash would lose them)."""
    done = []
    for folder in (f for f in INBOX.iterdir() if f.is_dir()) if INBOX.exists() else []:
        files = sorted(folder.glob("*.json"))  # whole notes only (written as .tmp, then renamed)
        if not files or time.time() - last_wake.get(folder.name, 0) < GAP:
            continue
        settled = time.time() - files[-1].stat().st_mtime >= QUIET
        waited = time.time() - files[0].stat().st_mtime >= GAP  # a page that never pauses still gets through
        if not (settled or waited):
            continue
        notes = []
        for file in files:
            try:
                notes.append(json.loads(file.read_text()))
            except ValueError:
                pass
        dropped = max(0, len(notes) - MAX_NOTES)
        notes = notes[-MAX_NOTES:]
        lines = (f"({dropped} earlier ones dropped)\n" if dropped else "") + "\n".join(
            f"- {n.get('at')}: {n.get('message')}"
            + (f"\n  data: {json.dumps(n['data'])[:4000]}" if n.get("data") is not None else "")
            for n in notes)
        text = (f"[Site] Your site {folder.name} (sites/{folder.name}/) sent "
                f"{'a notification' if len(notes) == 1 else f'{len(notes)} notifications'}:\n{lines}\n\n"
                f"The person just did this on the page, so they may be waiting: do what you planned "
                f"when you built it, then tell them in a line or two what you did (send_message). "
                f"Stay quiet only if the page told them nothing comes back.")
        db.execute("INSERT INTO events (source, text) VALUES ('site', ?)", (text,))
        done.append((folder.name, files))
    return done


db = connect()

# The harness's own schedules: the nightly dream (see dream.py) and the hourly
# commit (see commit.py). Schedules like any other, just not set by the agent.
for command, cron in [("/dream", "0 3 * * *"), ("/commit", "0 * * * *")]:
    if not db.execute("SELECT 1 FROM timers WHERE prompt = ? AND status = 'pending'", (command,)).fetchone():
        db.execute("INSERT INTO timers (prompt, due_at, cron) VALUES (?, ?, ?)",
                   (command, next_run(cron), cron))
print("scheduler: running")

while True:
    db.execute("BEGIN")  # fire + enqueue together: a crash can't lose or double a timer
    for timer in db.execute("""
        SELECT * FROM timers WHERE status = 'pending' AND due_at <= datetime('now')
    """).fetchall():
        if timer["cron"]:
            # A schedule stays pending and moves to its next run, counted from now.
            # So if the computer slept through 8 runs, it fires once now, not 8 times.
            db.execute("UPDATE timers SET due_at = ? WHERE id = ?", (next_run(timer["cron"]), timer["id"]))
            what = f"A schedule you set has fired (timer #{timer['id']}, {timer['cron']})"
        else:
            db.execute("UPDATE timers SET status = 'fired' WHERE id = ?", (timer["id"],))
            what = f"A follow-up you scheduled has fired (timer #{timer['id']})"
        # A harness command like /dream goes in as is: the worker handles it, not the agent.
        text = timer["prompt"] if timer["prompt"].startswith("/") else f"{what}: {timer['prompt']}"
        db.execute("INSERT INTO events (source, text, model) VALUES ('timer', ?, ?)", (text, timer["model"]))
        print(f"scheduler: timer #{timer['id']} fired -> inbox   {timer['prompt']!r}")
    try:
        db.execute("SAVEPOINT notes")
        notes = site_notes()
        db.execute("RELEASE notes")
    except Exception as error:  # a bad note must never stop the timers
        db.execute("ROLLBACK TO notes")
        db.execute("RELEASE notes")
        notes = []
        print(f"scheduler: site notes: {error}")
    db.execute("COMMIT")
    for site, files in notes:  # committed: now the notes can go
        last_wake[site] = time.time()
        for file in files:
            file.unlink(missing_ok=True)
        print(f"scheduler: {len(files)} note(s) from {site} -> inbox")
    if UPDATE_RESULT.exists():  # an update the agent asked for has finished: tell the person
        db.execute("INSERT INTO outbox (channel, text) VALUES (?, ?)",
                   (last_channel(db), UPDATE_RESULT.read_text()[:3500]))
        UPDATE_RESULT.unlink()
        print("scheduler: update result -> outbox")
    if (updates.UPDATES / ".installed").exists() and time.time() - last_update_check > UPDATE_EVERY:
        last_update_check = time.time()
        update_check()
    time.sleep(1)

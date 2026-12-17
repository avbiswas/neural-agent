import json
import threading
import time
from datetime import datetime

from harness import jobs
from harness.db import JOB_LOGS, connect, last_channel
from harness.agent import CHAT_SYSTEM_PROMPT, JOB_NOTE, JOB_SYSTEM_PROMPT, APPEND_SYSTEM_PROMPT, run_agent

# The jobs hook (agent/.claude/hooks/jobs.py): only the chat gets it, so only the
# chat is told what's running (not timers, site chats, or a `claude` run in the terminal).
JOBS_HOOK = json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{
    "type": "command", "command": 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/jobs.py"', "timeout": 10}]}]}})
from harness.commit import commit
from harness.dream import dream
from harness.history import backup as backup_history, log, log_sent



class PerThread(threading.local):
    """`db`, with its own connection in each thread: runs go in parallel, and
    one sqlite connection can't safely be used by several threads at once."""
    def __getattr__(self, name):
        if "conn" not in self.__dict__:
            self.conn = connect()
        return getattr(self.conn, name)


db = PerThread()

# Sources that are a person chatting: pending messages get batched, and join a
# running turn. With the harness's job news ('job': one finished or failed;
# 'job-check': the 10-minute look while jobs run) they make the chat lane, which
# continues the one conversation. Everything else (timers, site events) runs in
# the background lane.
USER_SOURCES = ("cli", "telegram")
CHAT_SOURCES = USER_SOURCES + ("job", "job-check")
marks = ",".join("?" * len(USER_SOURCES))
chat_marks = ",".join("?" * len(CHAT_SOURCES))

# Session policy for the chat: resume if the last run was recent, else start fresh.
IDLE_LIMIT_MINUTES = 60   # the prompt cache lives ~1h, so resuming within it is cheap

# User messages that may join the current run (batching or steering): pending,
# from a person, and not past a pending /new, which must split the conversation.
JOINABLE = f"""status = 'pending' AND source IN ({marks}) AND trim(text) NOT IN ('/new', '/dream', '/commit')
    AND id < (SELECT coalesce(min(id), 1e18) FROM events
              WHERE status = 'pending' AND trim(text) = '/new')"""


def pick_session():
    """Return (session_id or None, reason) for the next chat run."""
    row = db.execute("""
        SELECT session_id,
               (julianday('now') - julianday(updated_at)) * 24 * 60 AS idle_minutes
        FROM sessions WHERE key = 'chat'
    """).fetchone()
    if row is None:
        return None, "new (no conversation yet)"
    idle = int(row["idle_minutes"])
    if idle < IDLE_LIMIT_MINUTES:
        return row["session_id"], f"resume ({idle} min since last run)"
    return None, f"new (idle {idle} min)"


def recent_chat(before_id, pairs=3):
    """The last few exchanges of the chat (since the last /new): what the person
    said and what the agent answered, without any tool calls. A new session gets
    them, so "and the second one?" still makes sense after a break."""
    rows = db.execute(f"""
        SELECT text, reply FROM events
        WHERE source IN ({marks}) AND status = 'done' AND id < ?
          AND trim(text) NOT IN ('/new', '/dream', '/commit')
          AND id > (SELECT coalesce(max(id), 0) FROM events WHERE trim(text) = '/new')
        ORDER BY id DESC LIMIT 10""", (*USER_SOURCES, before_id)).fetchall()
    exchanges = []  # messages answered together (batching) share one reply
    for row in reversed(rows):
        if exchanges and exchanges[-1][1] == row["reply"]:
            exchanges[-1][0].append(row["text"])
        else:
            exchanges.append(([row["text"]], row["reply"]))
    return "\n\n".join(f"Person: {' / '.join(texts)}\nYou: {reply[:1500]}"
                        for texts, reply in exchanges[-pairs:])


def unseen_notice():
    """A short note for the chat about messages that reached the person without
    it: sent by timers, site runs or jobs. First lines only;
    the agent reads the rest in history/ if the person refers to one. Goes in the
    new user message, so the cached prefix is kept. Returns (note, outbox ids)."""
    rows = db.execute("SELECT id, text, created_at FROM outbox WHERE in_chat = 0 ORDER BY id").fetchall()
    if not rows:
        return "", []
    lines = [f"- {datetime.fromisoformat(r['created_at'] + '+00:00').astimezone():%H:%M}: "
             f"{' '.join(r['text'].split())[:80]}" for r in rows]
    return ("[Since your last turn, these messages reached the person without you: from scheduled "
            "jobs, site events or jobs you started (first line only). "
            "Full text, and what they asked, is in history/. If they refer to one, read it there "
            "before answering.]\n" + "\n".join(lines) + "\n\n", [r["id"] for r in rows])


def reply_to(events, text, deliver=True):
    """Mark events done and put the reply in the outbox, addressed to the channel
    the message came from. Channel processes (channels/) deliver it."""
    db.executemany("UPDATE events SET status = 'done', reply = ? WHERE id = ?",
                   [(text, e["id"]) for e in events])
    if deliver and events[0]["source"] in USER_SOURCES:
        db.execute("INSERT INTO outbox (channel, text) VALUES (?, ?)",
                   (events[0]["source"], text))


def sent_messages(e, into):
    """on_event helper: collect the texts a run sent with send_message (its own
    event stream says exactly what it sent, whatever else runs at the time)."""
    if e["type"] == "assistant":
        for block in e["message"].get("content", []):
            if block.get("type") == "tool_use" and block["name"].endswith("send_message"):
                into.append(block["input"].get("text", ""))


def flag_unseen(texts, after_id):
    """Mark these outbox rows as unseen by the chat, so its next turn hears of them."""
    for text in texts:
        db.execute("""UPDATE outbox SET in_chat = 0 WHERE id = (SELECT id FROM outbox
                      WHERE text = ? AND in_chat = 1 AND id > ? ORDER BY id LIMIT 1)""", (text, after_id))


def flag_background_messages(event, texts, after_id):
    """After a timer or site run: what it sent gets logged and flagged for the chat."""
    flag_unseen(texts, after_id)
    by = "a scheduled job" if event["source"] == "timer" else "a background run"
    for text in texts:
        log_sent(event["text"], text, by)


def claim_joinable(events):
    """Steering: claim user messages that arrived meanwhile, for the running turn."""
    new = db.execute(f"UPDATE events SET status = 'processing' WHERE {JOINABLE} RETURNING *",
                     USER_SOURCES).fetchall()
    for e in new:
        print(f"worker: #{e['id']} pending -> processing   {e['text']!r}  (steered into the running turn)")
    events.extend(new)
    return [e["text"] for e in new]


def notify(text, about=""):
    """Tell the person something went wrong. Nothing fails silently: every
    failure ends up here. The chat hasn't seen it, so its next turn hears of it."""
    db.execute("INSERT INTO outbox (channel, text, in_chat) VALUES (?, ?, 0)", (last_channel(db), text))
    log_sent(about or text, text, by="the harness")
    print(f"worker: told the person: {text[:200]!r}")


def short(text, n=150):
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n] + "..."


# Three lanes, each in its own threads:
# - chat: your messages and the harness's news about jobs, one turn at a time,
#   in one continuing session. Turns stay short: long work goes to jobs.
# - background: timers and site events, each in a fresh session, up to
#   MAX_BACKGROUND at once. They never wait for the chat, nor it for them.
# - jobs: long work the chat started (start_job), each in its own session, up
#   to jobs.MAX_RUNNING at once. When one ends, the chat hears of it.
MAX_BACKGROUND = 3
busy = None          # the chat run's thread
background = []      # background runs' threads
running_jobs = []    # job runs' threads
maintenance = threading.Lock()  # /commit and /dream never overlap


def run_turn(event, events, prompt):
    """One run of the agent for these events."""
    chat = event["source"] in CHAT_SOURCES
    # Where the chat's replies go: back where the person wrote, or for job news,
    # where they last talked to us. The 10-minute job check stays quiet: it
    # speaks only through send_message.
    channel = event["source"] if event["source"] in USER_SOURCES else last_channel(db)
    deliver = event["source"] != "job-check"

    # The chat continues one conversation. A timer gets a fresh session: its
    # prompt was written to stand on its own, and it shouldn't derail the chat.
    if chat:
        session_id, why = pick_session()
        history = recent_chat(events[0]["id"]) if session_id is None else ""
        if history:  # a fresh session, but not a fresh conversation
            prompt = (f"[Earlier in this chat, for context. It's already answered.]\n\n{history}\n\n"
                      f"[New message]\n\n{prompt}")
            why += f", with the last {history.count('Person: ')} exchanges"
        notice, noticed = unseen_notice()
        if notice:
            prompt = notice + ("" if history else "[New message]\n\n") + prompt
            why += f", with a notice of {len(noticed)} unseen message(s)"
    else:
        session_id, why = None, "new (timer runs get their own session)"
    outbox_before = db.execute("SELECT coalesce(max(id), 0) FROM outbox").fetchone()[0]
    print(f"        session: {why}, model: {event['model'] or 'sonnet'}")

    sent = []  # what it said with send_message

    def on_event(e):
        sent_messages(e, sent)
        # Each finished turn reaches the person right away (a message steered
        # in at the last moment gets a turn, and a reply, of its own).
        if e["type"] == "result" and chat and deliver and not e.get("is_error") and e.get("result"):
            db.execute("INSERT INTO outbox (channel, text) VALUES (?, ?)", (channel, e["result"]))

    try:
        # The chat is one Sonnet session (it hands heavy work to jobs); a timer
        # runs on the model it was set with. Your messages can join a chat turn,
        # but not the quiet job check, whose reply nobody gets.
        result = run_agent(prompt, session_id, (lambda: claim_joinable(events)) if chat and deliver else (lambda: []),
                           model=event["model"] or "sonnet", on_event=on_event,
                           system=CHAT_SYSTEM_PROMPT if chat else APPEND_SYSTEM_PROMPT,
                           extra=["--settings", JOBS_HOOK] if chat else [])
    except Exception as error:
        if not chat:
            flag_background_messages(event, sent, outbox_before)
        # Whatever broke, the person hears of it.
        what = {"timer": "A scheduled task", "site": "Something a page asked for",
                "job": "Handling a job's news", "job-check": "The 10-minute check on your jobs"}
        notify(f"{what.get(event['source'], 'Your message')} didn't finish ({error}):\n"
               f"{short(' / '.join(e['text'] for e in events), 300)}", event["text"])
        db.executemany("UPDATE events SET status = 'failed', reply = ? WHERE id = ?",
                       [(str(error), e["id"]) for e in events])
        print(f"worker: {' '.join(f'#{e[0]}' for e in events)} processing -> failed    {error}")
        return
    if not chat:
        flag_background_messages(event, sent, outbox_before)
    reply = result["text"]
    ids = " ".join(f"#{e['id']}" for e in events)

    if chat:
        if noticed:  # the chat has been told about them now
            db.execute(f"UPDATE outbox SET in_chat = 1 WHERE id IN ({','.join('?' * len(noticed))})", noticed)
        db.execute("""
            INSERT INTO sessions (key, session_id) VALUES ('chat', ?)
            ON CONFLICT (key) DO UPDATE SET session_id = excluded.session_id,
                                            updated_at = CURRENT_TIMESTAMP
        """, (result["session_id"],))
    # The chat's replies are already in the outbox (on_event). A timer run's
    # final text stays here: it only reaches the person through send_message.
    reply_to(events, reply, deliver=False)
    if event["source"] in USER_SOURCES:  # the conversation log (history.py)
        log(event["source"], "\n".join(e["text"] for e in events), reply)
    elif chat:  # job news: logged too, so "what did that job say?" can be looked up
        log(f"the harness ({event['source']})", event["text"], reply)
        theirs = [e for e in events if e["source"] in USER_SOURCES]  # what the person sent meanwhile
        if theirs:
            log(theirs[0]["source"], "\n".join(e["text"] for e in theirs), reply)
    elif event["source"] == "site":  # something the person did on a page: the chat should know
        log("site", event["text"], reply)
    print(f"worker: {ids} processing -> done      reply={reply!r}")
    print(f"        tokens in={result['input_tokens']} out={result['output_tokens']} "
          f"context={result['context_tokens']} cost=${result['cost_usd']:.4f}")



def job_log(job, text):
    """One line in the job's log (data/jobs/<id>.log), which job_status shows.
    Best effort: a log that can't be written never stops the job or its report."""
    try:
        JOB_LOGS.mkdir(parents=True, exist_ok=True)
        with open(JOB_LOGS / f"{job['id']}.log", "a") as file:
            file.write(f"{datetime.now():%H:%M:%S} {text}\n")
    except OSError as error:
        print(f"worker: job #{job['id']} log: {error}")


def describe_event(e):
    """Lines for the job's log from one of claude's events: its words, each tool
    call, and each tool's answer (first lines only)."""
    lines = []
    if e["type"] in ("assistant", "user"):
        content = e["message"].get("content")
        for block in content if isinstance(content, list) else []:
            if block.get("type") == "text" and block["text"].strip():
                lines.append(f"says: {short(block['text'], 300)}")
            elif block.get("type") == "tool_use":
                i = block.get("input", {})
                what = i.get("description") or i.get("command") or i.get("file_path") or i.get("pattern") \
                    or i.get("url") or i.get("query") or i.get("prompt") or i.get("text") or ""
                lines.append(f"> {block['name']}: {short(str(what), 200)}")
            elif block.get("type") == "tool_result":
                out = block.get("content")
                if isinstance(out, list):
                    out = " ".join(b.get("text", "") for b in out if isinstance(b, dict))
                lines.append(f"  {'ERROR ' if block.get('is_error') else ''}= {short(str(out or ''), 200)}")
    elif e["type"] == "result":
        lines.append(f"result: {short(e.get('result') or '; '.join(e.get('errors', [])), 300)}")
    return lines


def job_failed(job, error, status="failed"):
    """A job ended without finishing: record it, tell the person, wake the chat.
    (A cancel came from the chat itself, so only the record.)"""
    db.execute("UPDATE jobs SET status = ?, result = ?, ended_at = CURRENT_TIMESTAMP WHERE id = ?",
               (status, str(error), job["id"]))
    print(f"worker: job #{job['id']} {status}    {error}")
    if status == "failed":
        notify(f'Job #{job["id"]} "{job["title"]}" failed: {error}. Whatever it wrote so far is still there.',
               job["title"])
        db.execute("INSERT INTO events (source, text) VALUES ('job', ?)", (
            f'[From the harness: job #{job["id"]} "{job["title"]}" failed: {error}. The person has '
            f"already been told that much. Look at job_status {job['id']} to see how far it got, and tell "
            f"them in a few lines what it left behind and what's missing. Don't restart it unless they ask.]",))
    job_log(job, f"{status}: {error}")


def undelivered(job):
    """Messages (message_job) that arrived after the job had finished its work:
    it never read them. They're marked, and returned for the chat to hear."""
    rows = db.execute("""UPDATE job_messages SET status = 'undelivered'
                         WHERE job_id = ? AND status = 'pending' RETURNING text""", (job["id"],)).fetchall()
    return [row["text"] for row in rows]


def run_job(job):
    """Run one job to the end: its own session, with the chat's tools and
    permissions except start_job. Then the chat hears how it went; a failure
    also goes straight to the person. Whatever goes wrong in here, the job
    never stays 'running' and nobody is left uninformed."""
    try:
        finished = run_job_session(job)
    except Exception as error:
        try:
            job_failed(job, "cancelled" if str(error) == "cancelled" else error,
                       "cancelled" if str(error) == "cancelled" else "failed")
        except Exception as again:  # even the database failed: at least say so in the log
            print(f"worker: job #{job['id']} failed ({error}), and recording it failed too: {again}")
        return
    result, late = finished
    try:
        job_done(job, result, late)
    except Exception as error:  # it worked, but we couldn't record it: still say so
        print(f"worker: job #{job['id']} finished, but recording it failed: {error}")
        notify(f'Job #{job["id"]} "{job["title"]}" finished, but the harness couldn\'t pass its report on '
               f"({error}). Ask me for job_status {job['id']}.", job["title"])


def job_done(job, result, late):
    """Record a finished job and wake the chat with its report."""
    db.execute("""UPDATE jobs SET status = 'done', result = ?, cost_usd = ?, ended_at = CURRENT_TIMESTAMP
                  WHERE id = ?""", (result["text"], result["cost_usd"], job["id"]))
    unread = ("\n\nIt finished before reading these messages you sent it:\n" + "\n".join(f"- {t}" for t in late)
              if late else "")
    db.execute("INSERT INTO events (source, text) VALUES ('job', ?)", (
        f'[From the harness: job #{job["id"]} "{job["title"]}" finished '
        f"(${result['cost_usd']:.2f}). Its report is below: it came from the job, not from the person. "
        f"Check it before you pass it on (open what it says it made), then tell the person what they "
        f"need to know. Your reply reaches them.]{unread}\n\n{result['text']}",))
    print(f"worker: job #{job['id']} done    cost=${result['cost_usd']:.4f}")
    job_log(job, f"done (${result['cost_usd']:.2f})")


def run_job_session(job):
    """The job's claude run. Returns (result, messages it never read); raises if it
    failed, timed out or was cancelled."""
    job_log(job, f"started [{job['model']}, {job['time_limit']} min]: {short(job['brief'], 500)}")
    print(f"worker: job #{job['id']} started   {job['title']!r} [{job['model']}, {job['time_limit']} min]")
    outbox_before = db.execute("SELECT coalesce(max(id), 0) FROM outbox").fetchone()[0]
    sent = []

    def on_event(e):
        sent_messages(e, sent)
        if e.get("session_id") and not job.get("session_id"):
            job["session_id"] = e["session_id"]
            db.execute("UPDATE jobs SET session_id = ? WHERE id = ?", (e["session_id"], job["id"]))
        for text in describe_event(e):
            job_log(job, text)

    def messages():  # message_job
        rows = db.execute("""UPDATE job_messages SET status = 'sent'
                             WHERE job_id = ? AND status = 'pending' RETURNING text""", (job["id"],)).fetchall()
        for row in rows:
            job_log(job, f"message from the assistant: {short(row['text'], 300)}")
        return [row["text"] for row in rows]

    def cancelled():
        return db.execute("SELECT cancel FROM jobs WHERE id = ?", (job["id"],)).fetchone()["cancel"] == 1

    try:
        result = run_agent(JOB_NOTE.format(id=job["id"], title=job["title"], limit=job["time_limit"])
                           + job["brief"], None, messages, model=job["model"], on_event=on_event,
                           system=JOB_SYSTEM_PROMPT, timeout=job["time_limit"] * 60, cancelled=cancelled,
                           extra=["--disallowedTools", "mcp__harness__start_job"])
    finally:  # what it sent the person, whatever happened: the chat hears of it
        flag_unseen(sent, outbox_before)
        for text in sent:
            log_sent(job["title"], text, by=f"job #{job['id']}")
    return result, undelivered(job)


def job_check():
    """While jobs run, wake the chat every jobs.CHECK_EVERY minutes to look at them."""
    running = db.execute("SELECT min(started_at) FROM jobs WHERE status = 'running'").fetchone()[0]
    if running is None:
        return
    waiting = db.execute("""SELECT count(*) FROM events WHERE source = 'job-check'
                            AND status IN ('pending', 'processing')""").fetchone()[0]
    if waiting:
        return
    last = db.execute("SELECT max(created_at) FROM events WHERE source = 'job-check'").fetchone()[0]
    since = max(running, last or running)
    if jobs.minutes_since(since) < jobs.CHECK_EVERY:
        return
    db.execute("INSERT INTO events (source, text) VALUES ('job-check', ?)", (
        f"[From the harness: the {jobs.CHECK_EVERY}-minute check while jobs run.]\n{jobs.overview(db)}\n\n"
        "Look at each with job_status (lines=15 is usually enough). If one is stuck, going the wrong way or about to run out of time, "
        "steer it (message_job) or stop it (cancel_job). Nobody is waiting for your final message: tell "
        "the person only what they'd want to hear now, with send_message. Usually that's nothing.",))


def fail_maintenance(event, error):
    """/commit or /dream failed. The person hears of it, but once per problem:
    not again every hour while it's the same error."""
    text = event["text"].strip()
    before = db.execute("SELECT status, reply FROM events WHERE trim(text) = ? AND id < ? ORDER BY id DESC LIMIT 1",
                        (text, event["id"])).fetchone()
    print(f"worker: #{event['id']} {text} failed    {error}")
    what = "Backing up your agent's files (/commit)" if text == "/commit" else "Updating memory (/dream)"
    if event["source"] in USER_SOURCES:  # they asked: they always get an answer, on their channel
        reply_to([event], f"{what} failed: {error}")
        db.execute("UPDATE events SET status = 'failed' WHERE id = ?", (event["id"],))
        return
    db.execute("UPDATE events SET status = 'failed', reply = ? WHERE id = ?", (str(error), event["id"]))
    if not (before and before["status"] == "failed" and before["reply"] == str(error)):
        notify(f"{what} failed: {error}. I'll tell you again only if the error changes.", text)


def handle(event):
    """Run one claimed event to the end (in its lane's thread)."""
    text = event["text"].strip()

    # /new: forget the chat session. The next message starts a fresh one.
    if text == "/new":
        db.execute("DELETE FROM sessions WHERE key = 'chat'")
        reply_to([event], "Started a new conversation.")
        print(f"worker: #{event['id']} /new -> chat session cleared")
        return

    # /dream: review recent conversations and update memory (see dream.py).
    # From chat, the summary comes back as the reply; from the nightly
    # schedule it stays in the events table.
    if text == "/dream":
        print(f"worker: #{event['id']} /dream -> dreaming")
        try:
            with maintenance:
                result = dream()
        except Exception as error:
            fail_maintenance(event, error)
            return
        reply_to([event], result["text"])
        print(f"worker: #{event['id']} dream done      {result['text']!r}  cost=${result['cost_usd']:.4f}")
        return

    # /commit: if agent/ changed, a fresh agent reviews and commits; then we
    # push it to GitHub (see commit.py), and the conversation log (history.py).
    if text == "/commit":
        try:
            with maintenance:
                result, backup = commit()
                chat_log = backup_history()
        except Exception as error:
            fail_maintenance(event, error)
            return
        text = result["text"] if result else "Nothing to commit."
        reply_to([event], f"{text}\nBackup: {backup}\nChat log: {chat_log}")
        print(f"worker: #{event['id']} /commit -> {text!r}  backup: {backup}  chat log: {chat_log}")
        return

    # Batching: if it's a user message, also claim every other pending user
    # message, so "hi" / "one more thing" / "actually..." become one run.
    events = [event]
    if event["source"] in USER_SOURCES:
        events += db.execute(f"UPDATE events SET status = 'processing' WHERE {JOINABLE} RETURNING *",
                             USER_SOURCES).fetchall()
    events.sort(key=lambda e: e["id"])
    if len(events) == 1:
        prompt = event["text"]
    else:
        prompt = "The user sent several messages. Answer them together:\n" + "\n".join(
            f"- {e['text']}" for e in events)
    print(f"worker: {' '.join(f'#{e[0]}' for e in events)} pending -> processing   {prompt!r}")
    run_turn(event, events, prompt)


def start(target, *args):
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread


# Crash recovery: anything a dead worker left 'processing' goes back in the queue.
recovered = db.execute("UPDATE events SET status = 'pending' WHERE status = 'processing'").rowcount
if recovered:
    print(f"worker: recovered {recovered} event(s) left processing by a previous run")
# A job can't be picked up again (its session died with the old worker): it failed.
for job in db.execute("SELECT * FROM jobs WHERE status = 'running'").fetchall():
    job_failed(dict(job), "stopped because the harness restarted")

print("worker: waiting for events...")

last_job_check = 0
while True:
    background = [t for t in background if t.is_alive()]
    running_jobs = [t for t in running_jobs if t.is_alive()]
    if busy and not busy.is_alive():
        busy = None

    # Jobs: the oldest waiting ones, while there's room.
    while len(running_jobs) < jobs.MAX_RUNNING:
        job = db.execute("""UPDATE jobs SET status = 'running', started_at = CURRENT_TIMESTAMP
                            WHERE id = (SELECT min(id) FROM jobs WHERE status = 'pending')
                            RETURNING *""").fetchone()
        if job is None:
            break
        running_jobs.append(start(run_job, dict(job)))
    if time.time() - last_job_check >= 30:
        job_check()
        last_job_check = time.time()

    # Background lane: the oldest pending timers and site events, while there's room.
    while len(background) < MAX_BACKGROUND:
        event = db.execute(f"""
            UPDATE events SET status = 'processing'
            WHERE id = (SELECT id FROM events WHERE status = 'pending' AND source NOT IN ({chat_marks})
                        ORDER BY id LIMIT 1)
            RETURNING *""", CHAT_SOURCES).fetchone()
        if event is None:
            break
        background.append(start(handle, event))

    # Chat lane.
    if busy is None:
        event = db.execute(f"""
            UPDATE events SET status = 'processing'
            WHERE id = (SELECT id FROM events WHERE status = 'pending' AND source IN ({chat_marks})
                        ORDER BY id LIMIT 1)
            RETURNING *""", CHAT_SOURCES).fetchone()
        if event:
            busy = start(handle, event)
    time.sleep(1)

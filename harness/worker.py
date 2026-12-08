import time
from datetime import datetime

from harness.db import connect
from harness.agent import run_agent
from harness.commit import commit
from harness.dream import dream
from harness.history import backup as backup_history, log, log_sent

db = connect()

# Sources that are a person chatting. Their pending messages get batched;
# everything else (timers) runs one event at a time.
USER_SOURCES = ("cli", "telegram")
marks = ",".join("?" * len(USER_SOURCES))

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


def timer_messages_notice():
    """A short note for the chat about messages timers sent since its last turn,
    without their full text: the agent looks them up in history/ if the person
    refers to one. Goes in the new user message, so the cached prefix is kept."""
    rows = db.execute("SELECT text, created_at FROM outbox WHERE in_chat = 0 ORDER BY id").fetchall()
    if not rows:
        return ""
    lines = [f"- {datetime.fromisoformat(r['created_at'] + '+00:00').astimezone():%H:%M}: "
             f"{' '.join(r['text'].split())[:80]}" for r in rows]
    return ("[Since your last turn, scheduled jobs sent the person these messages (first line only). "
            "Full text is in history/ under \"sent by a scheduled job\". If they refer to one, "
            "read it there before answering.]\n" + "\n".join(lines) + "\n\n")


def reply_to(events, text):
    """Mark events done and put the reply in the outbox, addressed to the channel
    the message came from. Channel processes (channels/) deliver it."""
    db.executemany("UPDATE events SET status = 'done', reply = ? WHERE id = ?",
                   [(text, e["id"]) for e in events])
    if events[0]["source"] in USER_SOURCES:
        db.execute("INSERT INTO outbox (channel, text) VALUES (?, ?)",
                   (events[0]["source"], text))

def mark_timer_messages(event, outbox_before):
    """After a timer run: whatever it sent (only one event runs at a time, so
    every new outbox row is its) gets logged and flagged for the chat."""
    if event["source"] != "timer":
        return
    sent = db.execute("UPDATE outbox SET in_chat = 0 WHERE id > ? RETURNING text",
                      (outbox_before,)).fetchall()
    for row in sent:
        log_sent(event["text"], row["text"])

# Crash recovery: anything a dead worker left 'processing' goes back in the queue.
recovered = db.execute("UPDATE events SET status = 'pending' WHERE status = 'processing'").rowcount
if recovered:
    print(f"worker: recovered {recovered} event(s) left processing by a previous run")

print("worker: waiting for events...")

while True:
    # Claim the oldest pending event (pending -> processing) in one statement.
    event = db.execute("""
        UPDATE events SET status = 'processing'
        WHERE id = (SELECT id FROM events WHERE status = 'pending' ORDER BY id LIMIT 1)
        RETURNING *
    """).fetchone()

    if event is None:
        time.sleep(1)
        continue

    # /new: forget the chat session. The next message starts a fresh one.
    if event["text"].strip() == "/new":
        db.execute("DELETE FROM sessions WHERE key = 'chat'")
        reply_to([event], "Started a new conversation.")
        print(f"worker: #{event['id']} /new -> chat session cleared")
        continue

    # /dream: review recent conversations and update memory (see dream.py).
    # From chat, the summary comes back as the reply; from the nightly
    # schedule it stays in the events table.
    if event["text"].strip() == "/dream":
        print(f"worker: #{event['id']} /dream -> dreaming")
        try:
            result = dream()
        except Exception as error:
            db.execute("UPDATE events SET status = 'failed', reply = ? WHERE id = ?", (str(error), event["id"]))
            print(f"worker: #{event['id']} dream failed    {error}")
            continue
        reply_to([event], result["text"])
        print(f"worker: #{event['id']} dream done      {result['text']!r}  cost=${result['cost_usd']:.4f}")
        continue

    # /commit: if agent/ changed, a fresh agent reviews and commits; then we
    # push it to GitHub (see commit.py), and the conversation log (history.py).
    if event["text"].strip() == "/commit":
        try:
            result, backup = commit()
            chat_log = backup_history()
        except Exception as error:
            db.execute("UPDATE events SET status = 'failed', reply = ? WHERE id = ?", (str(error), event["id"]))
            print(f"worker: #{event['id']} commit failed    {error}")
            continue
        text = result["text"] if result else "Nothing to commit."
        reply_to([event], f"{text}\nBackup: {backup}\nChat log: {chat_log}")
        print(f"worker: #{event['id']} /commit -> {text!r}  backup: {backup}  chat log: {chat_log}")
        continue

    # Batching: if it's a user message, also claim every other pending user
    # message, so "hi" / "one more thing" / "actually..." become one run.
    events = [event]
    if event["source"] in USER_SOURCES:
        events += db.execute(f"UPDATE events SET status = 'processing' WHERE {JOINABLE} RETURNING *",
                             USER_SOURCES).fetchall()
    events.sort(key=lambda e: e["id"])
    ids = " ".join(f"#{e['id']}" for e in events)

    if len(events) == 1:
        prompt = event["text"]
    else:
        prompt = "The user sent several messages. Answer them together:\n" + "\n".join(
            f"- {e['text']}" for e in events)
    print(f"worker: {ids} pending -> processing   {prompt!r}")

    # Steering: user messages that arrive while the agent is running get
    # claimed and pushed straight into the running turn.
    def more_messages():
        if events[0]["source"] not in USER_SOURCES:
            return []
        new = db.execute(f"UPDATE events SET status = 'processing' WHERE {JOINABLE} RETURNING *",
                         USER_SOURCES).fetchall()
        for e in new:
            print(f"worker: #{e['id']} pending -> processing   {e['text']!r}  (steered into the running turn)")
        events.extend(new)
        return [e["text"] for e in new]

    # The chat continues one conversation. A timer gets a fresh session: its
    # prompt was written to stand on its own, and it shouldn't derail the chat.
    if event["source"] in USER_SOURCES:
        session_id, why = pick_session()
        history = recent_chat(events[0]["id"]) if session_id is None else ""
        if history:  # a fresh session, but not a fresh conversation
            prompt = (f"[Earlier in this chat, for context. It's already answered.]\n\n{history}\n\n"
                      f"[New message]\n\n{prompt}")
            why += f", with the last {history.count('Person: ')} exchanges"
    else:
        session_id, why = None, "new (timer runs get their own session)"
    notice = timer_messages_notice() if event["source"] in USER_SOURCES else ""
    if notice:
        prompt = notice + ("" if prompt.startswith("[Earlier") else "[New message]\n\n") + prompt
        why += ", with a notice of timer messages"
    outbox_before = db.execute("SELECT coalesce(max(id), 0) FROM outbox").fetchone()[0]
    print(f"        session: {why}, model: {event['model'] or 'sonnet'}")
    try:
        # The chat is one Sonnet session (it hands heavy work to Opus itself);
        # a timer runs on the model it was set with.
        result = run_agent(prompt, session_id, more_messages, model=event["model"] or "sonnet")
    except Exception as error:
        mark_timer_messages(event, outbox_before)
        db.executemany("UPDATE events SET status = 'failed', reply = ? WHERE id = ?",
                       [(str(error), e["id"]) for e in events])
        print(f"worker: {' '.join(f'#{e[0]}' for e in events)} processing -> failed    {error}")
        continue
    mark_timer_messages(event, outbox_before)
    if notice:  # the chat has been told about them now
        db.execute("UPDATE outbox SET in_chat = 1 WHERE in_chat = 0")
    reply = result["text"]
    ids = " ".join(f"#{e['id']}" for e in events)

    if event["source"] in USER_SOURCES:
        db.execute("""
            INSERT INTO sessions (key, session_id) VALUES ('chat', ?)
            ON CONFLICT (key) DO UPDATE SET session_id = excluded.session_id,
                                            updated_at = CURRENT_TIMESTAMP
        """, (result["session_id"],))
    # -> outbox, delivered by channels/console.py / telegram.py. A timer run's final
    # text stays here: it only reaches the person through send_message.
    reply_to(events, reply)
    if event["source"] in USER_SOURCES:  # the conversation log (history.py)
        log(event["source"], "\n".join(e["text"] for e in events), reply)
    elif event["source"] == "site":  # something the person did on a page: the chat should know
        log("site", event["text"], reply)
    print(f"worker: {ids} processing -> done      reply={reply!r}")
    print(f"        tokens in={result['input_tokens']} out={result['output_tokens']} "
          f"context={result['context_tokens']} cost=${result['cost_usd']:.4f}")

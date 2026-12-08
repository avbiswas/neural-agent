import threading
import time
from datetime import datetime

from harness.db import connect, last_channel
from harness.agent import run_agent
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

# Sources that are a person chatting: the chat lane, where pending messages
# get batched. Everything else (timers, site events) runs in the background lane.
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


def unseen_notice():
    """A short note for the chat about messages that reached the person without
    it: sent by timers, or by a side session while it was busy. First lines only;
    the agent reads the rest in history/ if the person refers to one. Goes in the
    new user message, so the cached prefix is kept. Returns (note, outbox ids)."""
    rows = db.execute("SELECT id, text, created_at FROM outbox WHERE in_chat = 0 ORDER BY id").fetchall()
    if not rows:
        return "", []
    lines = [f"- {datetime.fromisoformat(r['created_at'] + '+00:00').astimezone():%H:%M}: "
             f"{' '.join(r['text'].split())[:80]}" for r in rows]
    return ("[Since your last turn, these messages reached the person without you: from scheduled "
            "jobs, site events, or a side session that answered while you were busy (first line only). "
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


def claim_joinable(events, note=""):
    """Steering: claim user messages that arrived meanwhile, for the running turn."""
    new = db.execute(f"UPDATE events SET status = 'processing' WHERE {JOINABLE} RETURNING *",
                     USER_SOURCES).fetchall()
    for e in new:
        print(f"worker: #{e['id']} pending -> processing   {e['text']!r}  (steered into the running turn{note})")
    events.extend(new)
    return [e["text"] for e in new]


# Two lanes, each in its own threads:
# - chat: your messages, one main session at a time. Its turn can end while
#   claude keeps going (a background Opus task is still working, and claude
#   waits for it, then carries on). In that state ('draining') the chat can't
#   hear new messages, so a side session (a fork of it) answers them meanwhile.
# - background: timers and site events, each in a fresh session, up to
#   MAX_BACKGROUND at once. They never wait for the chat, nor it for them.
MAX_BACKGROUND = 3
busy = None          # the chat run: {"thread", "draining", "session_id"}
side = None          # the side session's thread
background = []      # background runs' threads
maintenance = threading.Lock()  # /commit and /dream never overlap


def run_turn(event, events, prompt):
    """One run of the agent for these events."""
    chat = event["source"] in USER_SOURCES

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
        # Each finished turn reaches the person right away, not when claude
        # exits (which waits for background tasks).
        if e["type"] == "result" and chat:
            busy["session_id"] = e["session_id"]
            if not e.get("is_error") and e.get("result"):
                db.execute("INSERT INTO outbox (channel, text) VALUES (?, ?)", (event["source"], e["result"]))
            busy["draining"] = True  # stdin closes now: new messages go to a side session

    try:
        # The chat is one Sonnet session (it hands heavy work to Opus itself);
        # a timer runs on the model it was set with.
        result = run_agent(prompt, session_id, (lambda: claim_joinable(events)) if chat else (lambda: []),
                           model=event["model"] or "sonnet", on_event=on_event)
    except Exception as error:
        if not chat:
            flag_background_messages(event, sent, outbox_before)
        if event["source"] == "timer":  # a schedule that broke must not fail silently
            db.execute("INSERT INTO outbox (channel, text) VALUES (?, ?)",
                       (last_channel(db), f"A scheduled task didn't finish ({error}):\n{event['text'][:300]}"))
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
    if chat:  # the conversation log (history.py)
        log(event["source"], "\n".join(e["text"] for e in events), reply)
    elif event["source"] == "site":  # something the person did on a page: the chat should know
        log("site", event["text"], reply)
    print(f"worker: {ids} processing -> done      reply={reply!r}")
    print(f"        tokens in={result['input_tokens']} out={result['output_tokens']} "
          f"context={result['context_tokens']} cost=${result['cost_usd']:.4f}")



SIDE_NOTE = """[You're a side session: a copy of the chat, answering while the main session \
waits on a background task it started (it can't hear messages until that finishes). \
Keep it brief. Don't hand new work to Opus or start long tasks here: if they want \
something big, say you'll take it once the current task is done. To see what the \
background task is doing right now, run: progress {session_id}]

"""


def side_turn(events):
    """Answer user messages while the chat run is draining: fork its session
    (--fork-session leaves the original untouched) and reply from the copy.
    What the person got is flagged, so the chat hears of it on its next turn."""
    texts = [e["text"] for e in events]
    prompt = texts[0] if len(texts) == 1 else (
        "The user sent several messages. Answer them together:\n" + "\n".join(f"- {t}" for t in texts))
    print(f"worker: {' '.join(f'#{e[0]}' for e in events)} pending -> processing   {prompt!r}")
    print(f"        session: side (fork of {busy['session_id']}, which is busy with a background task)")
    outbox_before = db.execute("SELECT coalesce(max(id), 0) FROM outbox").fetchone()[0]
    sent = []
    try:
        result = run_agent(SIDE_NOTE.format(session_id=busy["session_id"]) + prompt, busy["session_id"],
                           lambda: claim_joinable(events, ", side session"), extra=["--fork-session"],
                           on_event=lambda e: sent_messages(e, sent))
    except Exception as error:
        flag_unseen(sent, outbox_before)
        db.executemany("UPDATE events SET status = 'failed', reply = ? WHERE id = ?",
                       [(str(error), e["id"]) for e in events])
        print(f"worker: side session failed    {error}")
        return
    reply_to(events, result["text"])
    flag_unseen(sent + [result["text"]], outbox_before)  # its send_messages and its reply
    log(f"{events[0]['source']} · side session, while a background task ran",
        "\n".join(e["text"] for e in events), result["text"])
    print(f"worker: side session done      reply={result['text']!r}  cost=${result['cost_usd']:.4f}")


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
            db.execute("UPDATE events SET status = 'failed', reply = ? WHERE id = ?", (str(error), event["id"]))
            print(f"worker: #{event['id']} dream failed    {error}")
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
            db.execute("UPDATE events SET status = 'failed', reply = ? WHERE id = ?", (str(error), event["id"]))
            print(f"worker: #{event['id']} commit failed    {error}")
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

print("worker: waiting for events...")

while True:
    background = [t for t in background if t.is_alive()]
    if busy and not busy["thread"].is_alive():
        busy = None
    if side and not side.is_alive():
        side = None

    # Background lane: the oldest pending timers and site events, while there's room.
    while len(background) < MAX_BACKGROUND:
        event = db.execute(f"""
            UPDATE events SET status = 'processing'
            WHERE id = (SELECT id FROM events WHERE status = 'pending' AND source NOT IN ({marks})
                        ORDER BY id LIMIT 1)
            RETURNING *""", USER_SOURCES).fetchone()
        if event is None:
            break
        background.append(start(handle, event))

    # Chat lane.
    if busy is None:
        event = db.execute(f"""
            UPDATE events SET status = 'processing'
            WHERE id = (SELECT id FROM events WHERE status = 'pending' AND source IN ({marks})
                        ORDER BY id LIMIT 1)
            RETURNING *""", USER_SOURCES).fetchone()
        if event:
            busy = {"draining": False, "session_id": None}
            busy["thread"] = start(handle, event)
    elif busy["draining"] and side is None:
        # The chat waits on a background task: a side session answers meanwhile.
        # (/new, /commit... typed now wait until the chat run is over.)
        events = db.execute(f"UPDATE events SET status = 'processing' WHERE {JOINABLE} RETURNING *",
                            USER_SOURCES).fetchall()
        if events:
            side = start(side_turn, sorted(events, key=lambda e: e["id"]))
    time.sleep(1)

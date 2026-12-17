"""The only engine-specific code. To use Codex (or anything else), rewrite
run_agent(): run a prompt, optionally resume a session, return text + session id.
(Steering is optional: an engine that can't do it just never calls more_messages.)"""
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).parents[1]           # the repo
AGENT_HOME = ROOT / "data" / "agent-home"   # the agent's own $HOME (and ~/.claude)
AGENT_BIN = Path("/usr/local/lib/agent-bin")  # bin/claude, in the image: first on the agent's PATH
WORKSPACE = ROOT / "agent"                  # where the agent works
MEMORY = WORKSPACE / "memory"               # its memory across sessions (see agent/CLAUDE.md)
# The workspace is a git repo, but its history lives here, outside agent/
# (agent/ itself sits inside this project's repo). GIT_DIR points git at it.
WORKSPACE_GIT = ROOT / "data" / "workspace.git"

# The agent runs in its own container (runner.py); the harness reaches it over
# a socket. Our MCP server is a separate service the agent calls over HTTP.
RUNNER = os.environ.get("RUNNER", "127.0.0.1:9000")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:8001/mcp")
# The same server's plain status page of jobs, for the hook that tells the agent
# what's running (agent/.claude/hooks/jobs.py).
JOBS_URL = MCP_URL.rsplit("/", 1)[0] + "/jobs"

# Only the built-in tools the agent needs. Leaving out Claude Code's own
# scheduling/notification tools (CronCreate, ScheduleWakeup, PushNotification...)
# matters: they only live inside one session, so they'd silently never fire.
TOOLS = "Bash,Read,Edit,Write,Grep,Glob,WebSearch,WebFetch,Skill,ToolSearch,Task"

# Added on top of Claude Code's own system prompt, in pieces: what every run of
# the assistant gets (the chat, timers, /commit, /dream), what only the chat
# gets (jobs), and what a job gets instead. Only the last message of a turn
# reaches the person (see `result`); everything before it stays internal.
ASSISTANT = """\
You are a personal assistant that the person can reach at any time. You are not \
running all the time: a harness wakes you up for each incoming message or event, \
you handle it in one turn, and then you stop until the next one. The person talks \
to you through a chat app, and they only see the final message of each turn. \
Anything you write before or between tool calls is never shown to them. So make \
your final message a complete answer on its own: what you did, what you found, \
or what you need from them. Write it like a chat message, not a report.

You also have a send_message tool that messages the person immediately, while \
you're still working. Use it for one short heads-up before work in your own turn \
that will take more than a minute, like web research ("On it, this will take a \
few minutes."). Skip it for quick answers. Don't narrate your steps with it, and \
don't repeat your final message, which they get anyway.

You can wake yourself up later with set_followup: for reminders, or to check \
back on something ("see if the build finished in 20 minutes"). For anything \
that repeats ("every morning", "each Monday") use create_schedule. When a timer \
fires, a fresh session of you gets its prompt. In that turn nobody is waiting \
for your final message and it is never delivered: if the person should hear \
something, say it with send_message. If there is nothing worth telling them, \
stay quiet. Timers can run on Opus: set model="opus" on set_followup or \
create_schedule when the work needs it.

"""

COMMON = """\
You run on a harness the person installed (github.com/avbiswas/neural-agent). \
For anything about updating yourself (the app, the harness, the agent): a new \
version, what it brings, or doing the update, use the updating skill.

Some actions need the person's approval: they get asked, and your tool call \
waits for their answer. If they say no, don't try to get the same thing done \
another way. Tell them what you couldn't do."""

JOBS = """

You run on a fast model, and you stay free for the person: never do long work \
in your own turn. Hand heavy work (research, coding, building sites or complex \
HTML, multi-step plans, anything over a few minutes) to a job with start_job, on \
model="opus", and do the same whenever the person asks for Opus. A job is a \
separate session with your tools and permissions. It doesn't see this chat: \
write the brief so it stands on its own (the goal, what the person said, links, \
constraints, what "done" looks like). Give it a budget too: "test on the \
smallest run that proves it works", and the time it has (time_limit, 30 \
minutes unless the work needs more). Then end your turn with one line saying \
it's started (that is the heads-up: no send_message as well). The harness wakes \
you when a job finishes or fails, and every 10 minutes while jobs run: then look \
with job_status, steer with message_job or stop with cancel_job, and tell the \
person what matters. When a job finishes, check its result before you pass it \
on. If it failed, tell the person what failed and what it left behind; don't \
restart it unless they ask."""

APPEND_SYSTEM_PROMPT = ASSISTANT + COMMON        # timers, /commit, /dream
CHAT_SYSTEM_PROMPT = ASSISTANT + COMMON + JOBS   # the chat

# A job (start_job) gets this instead: it is the long work, and it reports back.
JOB_SYSTEM_PROMPT = """\
You are a job: a separate session that the person's assistant started for one \
task. You get its brief, not the conversation. You have the assistant's tools \
and permissions, but you can't start jobs. Do the work yourself, fully, in this \
session. Nobody is watching it: your final message goes back to the assistant, \
who checks it and tells the person. Make it a complete report: what you did, \
what you found, where the files are, and anything that didn't work. Don't \
message the person (send_message) unless the brief asks you to. You have a time \
limit (in the brief's header); past it you're stopped, so finish, or report \
where you got to, in time. Messages that start with "[Job #N, from the \
assistant]" come from the assistant while you work: follow them.

""" + COMMON

JOB_NOTE = """[Job #{id}: "{title}". Time limit: {limit} minutes.]

"""


def read_env_file(*names):
    """Read KEY=value (or export KEY=value) lines from .env / .envrc."""
    values = {}
    for name in names:
        path = ROOT / name
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip().removeprefix("export ").strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("'\"")
    return values


def agent_env():
    """A clean environment: nothing from your shell leaks in, and HOME points at
    the agent's own home, so Claude Code ignores your plugins, skills, MCP, CLAUDE.md."""
    config = {**read_env_file(".env", ".envrc"), **{k: v for k, v in os.environ.items() if v}}  # a blank variable doesn't hide .env
    token = config.get("CLAUDE_CODE_OAUTH_TOKEN")
    if not token:
        raise RuntimeError("No CLAUDE_CODE_OAUTH_TOKEN. Run ./setup to add your Claude login")
    return {
        # Tools the agent installs go in its own home (a volume), so they
        # survive restarts and image rebuilds without touching the Dockerfile.
        # First, though, our `claude` for its terminal (bin/claude), when it's there (Docker).
        "PATH": (f"{AGENT_BIN}:" if (AGENT_BIN / "claude").exists() else "")
                + f"{AGENT_HOME}/.local/bin:{AGENT_HOME}/.fly/bin:{os.environ['PATH']}",
        "NPM_CONFIG_PREFIX": f"{AGENT_HOME}/.local",   # npm install -g lands there too
        "HOME": str(AGENT_HOME),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "TZ": os.environ.get("TZ", "UTC"),          # the person's timezone, for "at 6pm"
        "CLAUDE_CODE_OAUTH_TOKEN": token,          # subscription login via `claude setup-token`
        # The same login, for a `claude` the agent runs itself: Claude Code keeps the one above out
        # of the commands it runs, and bin/claude turns this one back into it.
        "AGENT_CLAUDE_LOGIN": token,
        "DISABLE_AUTOUPDATER": "1",                # don't install updates into the agent's home
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",    # memory is ours to build, not Claude Code's
        # No background tasks (subagents or commands that outlive a turn): long
        # work goes to jobs (start_job), which the harness watches and reports.
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "JOBS_URL": JOBS_URL,                      # for the jobs hook (agent/.claude/hooks/jobs.py)
        "MCP_TOOL_TIMEOUT": "600000",              # let `approve` wait for the person (ms)
        # Where the agent's sites are reachable (the sites skill prints links with it).
        "SITES_URL": config.get("SITES_URL", "http://127.0.0.1:8080"),
        # The secrets page, for links when the agent needs a key (secrets skill).
        "SECRETS_URL": config.get("SECRETS_URL", "http://127.0.0.1:8081"),
        # Plain `git` in agent/ uses the workspace repo. (No GitHub login: the
        # harness pushes the backup, see commit.py.)
        "GIT_DIR": str(WORKSPACE_GIT),
        "GIT_WORK_TREE": str(WORKSPACE),
    }


def git(*args):
    """Run git on the workspace repo (from the harness side, not as the agent)."""
    env = {**os.environ, "GIT_DIR": str(WORKSPACE_GIT), "GIT_WORK_TREE": str(WORKSPACE)}
    return subprocess.run(["git", *args], env=env, capture_output=True, text=True)


def prepare_repo():
    """Create the workspace repo the first time."""
    if not (WORKSPACE_GIT / "HEAD").exists():
        git("init", "-q", "-b", "main")
        git("config", "user.name", "agent")
        git("config", "user.email", "agent@localhost")
    # Never commit things that look like secrets, whatever the agent writes.
    # history/ is the conversation log, which has its own repo (history.py), and
    # uploads/ holds files you sent: often big, often private, so not backed up.
    (WORKSPACE_GIT / "info" / "exclude").write_text(".env*\n*.key\nsecrets/\nhistory/\nuploads/\n")


def mcp_config():
    """Our MCP server (mcp_server.py), a separate service reached over HTTP.
    Its tools show up to the agent as mcp__harness__<tool>."""
    return {"mcpServers": {"harness": {"type": "http", "url": MCP_URL}}}


def trust_workspace():
    """Claude Code ignores a project's .claude/settings.json until you accept a
    one-time "trust this folder" dialog. This is the agent's own home, so we
    record that answer for it directly."""
    path = AGENT_HOME / ".claude.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    project = data.setdefault("projects", {}).setdefault(str(WORKSPACE), {})
    if not project.get("hasTrustDialogAccepted"):
        project["hasTrustDialogAccepted"] = True
        path.write_text(json.dumps(data, indent=2))


def prepare_home():
    """Runs in the runner before each turn: the agent's home and memory files."""
    AGENT_HOME.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(exist_ok=True)
    trust_workspace()
    prepare_repo()
    # Start with empty memory files the first time; the agent fills them in.
    (MEMORY / "notes").mkdir(parents=True, exist_ok=True)
    for name, heading in [("instructions.md", "# Standing orders"), ("index.md", "# Memory index")]:
        if not (MEMORY / name).exists():
            (MEMORY / name).write_text(heading + "\n")


def run_agent(prompt, session_id=None, more_messages=lambda: [], model="sonnet",
              tools=TOOLS, system=APPEND_SYSTEM_PROMPT, harness=True, extra=(), on_event=None,
              timeout=1800, cancelled=lambda: False):
    """Run one turn on `model` ('sonnet' or 'opus'). session_id=None starts a
    new session, otherwise resumes it (keep one model per session).
    For site chats (web/sites.py): harness=False leaves out our MCP tools and
    approvals, extra adds CLI arguments, and on_event sees every event live.
    timeout: seconds before the run is stopped. cancelled(): checked about once
    a second; True stops the run (a job the agent cancelled).

    Steering: while the turn runs we call more_messages() about once a second.
    Any texts it returns are written to the running process, and Claude reads
    them at its next step, so the user can redirect a turn that's in progress."""
    # stream-json in both directions: user messages go in on stdin as JSON
    # lines, and events come out on stdout as JSON lines. The process lives
    # until we close stdin.
    command = ["-p", "--input-format", "stream-json",
               "--output-format", "stream-json", "--verbose",
               "--model", model, "--tools", tools,
               "--append-system-prompt", system,
               # Auto mode: a classifier lets ordinary commands run and blocks
               # risky ones.
               "--permission-mode", "auto"]
    if harness:
        # Our MCP tools, and approvals: writes to outside systems (the "ask"
        # list in agent/.claude/settings.json) always go to the person,
        # through our MCP server (approve in mcp_server.py).
        command += ["--mcp-config", json.dumps(mcp_config()),
                    "--permission-prompt-tool", "mcp__harness__approve"]
    command += list(extra)
    if session_id:
        command += ["--resume", session_id]
    # Claude runs in the runner container. We send it the arguments, and from
    # then on the socket is claude's stdin (to it) and stdout (from it).
    host, port = RUNNER.split(":")
    sock = socket.create_connection((host, int(port)))
    stdin, stdout = sock.makefile("w"), sock.makefile("r")
    stdin.write(json.dumps(command) + "\n")

    def send(text):
        stdin.write(json.dumps({"type": "user",
                                "message": {"role": "user", "content": text}}) + "\n")
        stdin.flush()

    # A background thread reads stdout, so the loop below can also check for
    # new messages while Claude is busy.
    lines = queue.Queue()
    def read_stdout():
        for line in iter(stdout.readline, ""):
            lines.put(line)
        lines.put(None)  # process exited
    threading.Thread(target=read_stdout, daemon=True).start()

    def hang_up():
        # The runner kills claude when we hang up. shutdown() first: close()
        # alone waits for the makefile() streams, so the runner never notices.
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # already gone
        sock.close()

    try:
        results, context_tokens = _run_loop(prompt, send, lines, stdin, more_messages, cancelled,
                                            on_event, timeout)
    finally:
        hang_up()  # every way out, errors included: a run never outlives its caller
    return _finish(results, context_tokens, prompt, session_id, more_messages, model, tools, system,
                   harness, extra, on_event, timeout, cancelled)


def _run_loop(prompt, send, lines, stdin, more_messages, cancelled, on_event, timeout):
    """Send the prompt, feed in messages, read events until claude exits.
    Returns (result events, context size). Raises on timeout or cancel."""
    send(prompt)
    # Monotonic, not the wall clock: time the computer spends asleep doesn't
    # count, so a run that was going when it slept isn't killed on waking.
    results, last_check, deadline, stdin_open = [], 0, time.monotonic() + timeout, True
    context_tokens = 0  # size of the conversation at the latest model call
    stop = None  # why we're stopping it, if we are
    while True:
        if time.time() - last_check >= 1:
            if stdin_open:  # before its result: once that's in, a message or cancel is too late
                for text in more_messages():
                    send(text)
                if cancelled():
                    stop = "cancelled"
            last_check = time.time()
        if time.monotonic() > deadline:
            stop = f"timed out after {timeout // 60} minute{'' if timeout // 60 == 1 else 's'}"
        if stop:
            raise RuntimeError(stop)  # the caller hangs up
        try:
            line = lines.get(timeout=0.2)
        except queue.Empty:
            continue
        if line is None:
            break
        event = json.loads(line)
        if on_event:
            on_event(event)
        if event["type"] == "assistant" and event["message"].get("usage"):
            u = event["message"]["usage"]
            context_tokens = (u["input_tokens"] + u.get("cache_creation_input_tokens", 0)
                              + u.get("cache_read_input_tokens", 0) + u["output_tokens"])
        if event["type"] == "result":
            results.append(event)
            # The turn is over: closing stdin tells claude to exit. (A message
            # that slipped in just before this still gets its own result.)
            if stdin_open:
                stdin.write(json.dumps({"type": "close_stdin"}) + "\n")
                stdin.flush()
                stdin_open = False
    return results, context_tokens


def _finish(results, context_tokens, prompt, session_id, more_messages, model, tools, system,
            harness, extra, on_event, timeout, cancelled):
    """The run's outcome from its result events (or the error it ended with)."""
    if not results:
        raise RuntimeError("agent exited without a result")
    if results[-1].get("is_error"):
        error = results[-1].get("result") or "; ".join(results[-1].get("errors", []))
        # The saved session is gone (deleted, or a different machine): start fresh.
        if session_id and "No conversation found" in error:
            print("agent: session not found, starting a new one")
            return run_agent(prompt, None, more_messages, model, tools, system, harness, extra, on_event,
                             timeout, cancelled)
        raise RuntimeError(error)
    usage = [r["usage"] for r in results]
    return {
        "text": "\n\n".join(r["result"] for r in results),
        "session_id": results[-1]["session_id"],
        "cost_usd": sum(r.get("total_cost_usd") or 0 for r in results),
        "input_tokens": sum(u["input_tokens"] + u["cache_creation_input_tokens"]
                            + u["cache_read_input_tokens"] for u in usage),
        "output_tokens": sum(u["output_tokens"] for u in usage),
        "context_tokens": context_tokens,
    }


if __name__ == "__main__":
    print(run_agent(" ".join(sys.argv[1:]) or input("Enter your prompt> ")))

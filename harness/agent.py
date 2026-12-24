"""Engine-agnostic agent interface.

Routes prompts, session resumption, steering, cancellation, and streaming events
through the configured Engine adapter (harness/engines/). Callers can use role
defaults from data/agents.json, pass `agent_name=...`, `engine=...`, or a
prefixed model spec like 'agy:gemini-4-neon-high' or 'claude:opus'.
"""
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from harness.engines import Engine, get_engine, resolve_engine_and_model

ROOT = Path(__file__).parents[1]             # the repo
AGENT_HOME = ROOT / "data" / "agent-home"    # the agent's own $HOME
AGENT_BIN = Path("/usr/local/lib/agent-bin") # bin/claude, in the image: first on the agent's PATH
WORKSPACE = ROOT / "agent"                   # where the agent works
MEMORY = WORKSPACE / "memory"                # its memory across sessions (see agent/CLAUDE.md & agent/AGENTS.md)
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

# Default built-in toolset for engines that accept a --tools allowlist (e.g. Claude Code).
TOOLS = "Bash,Read,Edit,Write,Grep,Glob,WebSearch,WebFetch,Skill,ToolSearch,Task"

# Added on top of the engine's own system prompt, in pieces: what every run of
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
stay quiet. Timers can run on any configured agent: pass agent="<name>" on \
set_followup or create_schedule when the work needs a specific one.

"""

COMMON = """\
You run on a harness the person installed (github.com/avbiswas/neural-agent). \
For anything about updating yourself (the app, the harness, the agent): a new \
version, what it brings, or doing the update, use the updating skill.

Some actions need the person's approval: they get asked, and your tool call \
waits for their answer. If they say no, don't try to get the same thing done \
another way. Tell them what you couldn't do.

You also have access to other configured agents (potentially on different \
engines or models). Call list_agents to see which agents are available and what \
each is good for. When the person asks you to have a specific agent do \
something ("ask X to ..."), look it up with list_agents and either delegate \
directly with ask_agent(agent=..., prompt=...) (or set background=True to queue \
it as an internal background job) or assign it a delayed/recurring job with \
set_followup / create_schedule(agent=...)."""

JOBS = """

Stay free for the person: never do long work in your own turn. Hand heavy work \
(research, coding, building sites or complex HTML, multi-step plans, anything \
over a few minutes) to a job with start_job, passing agent="<name>" when a \
specific agent is requested. A job is a separate session with your tools and \
permissions. It doesn't see this chat: write the brief so it stands on its own \
(the goal, what the person said, links, constraints, what "done" looks like). \
Give it a budget too: "test on the smallest run that proves it works", and the \
time it has (time_limit, 30 minutes unless the work needs more). Then end your \
turn with one line saying it's started (that is the heads-up: no send_message \
as well). The harness wakes you when a job finishes or fails, and every 10 \
minutes while jobs run: then look with job_status, steer with message_job or \
stop with cancel_job, and tell the person what matters. When a job finishes, \
check its result before you pass it on. If it failed, tell the person what \
failed and what it left behind; don't restart it unless they ask."""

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


def load_config():
    """Merged config from .env / .envrc plus non-empty process env vars."""
    return {**read_env_file(".env", ".envrc"), **{k: v for k, v in os.environ.items() if v}}


def agent_env(engine: Engine | str | None = None):
    """A clean environment: nothing from your shell leaks in, and HOME points at
    the agent's own home, so the CLI ignores your personal plugins/skills/MCP."""
    config = load_config()
    eng = engine if isinstance(engine, Engine) else get_engine(engine, config)
    base = {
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
        "JOBS_URL": JOBS_URL,                       # for the jobs hook (agent/.claude/hooks/jobs.py)
        # Where the agent's sites are reachable (the sites skill prints links with it).
        "SITES_URL": config.get("SITES_URL", "http://127.0.0.1:8080"),
        # The secrets page, for links when the agent needs a key (secrets skill).
        "SECRETS_URL": config.get("SECRETS_URL", "http://127.0.0.1:8081"),
        # The admin API, so the `agents` CLI/SDK inside the runner can query agents & status.
        "ADMIN_URL": config.get("ADMIN_URL", "http://127.0.0.1:8082"),
        # Plain `git` in agent/ uses the workspace repo. (No GitHub login: the
        # harness pushes the backup, see commit.py.)
        "GIT_DIR": str(WORKSPACE_GIT),
        "GIT_WORK_TREE": str(WORKSPACE),
    }
    # Preserve D-Bus / keyring vars if the runner initialized a Linux keyring session.
    for key in ("DBUS_SESSION_BUS_ADDRESS", "GNOME_KEYRING_CONTROL", "XDG_RUNTIME_DIR"):
        if os.environ.get(key):
            base[key] = os.environ[key]
    return {**base, **eng.env(base, config)}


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


def prepare_home(engine: Engine | str | None = None, mcp_url: str = MCP_URL):
    """Runs in the runner before each turn: the agent's home, engine config, and memory files."""
    AGENT_HOME.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(exist_ok=True)
    eng = engine if isinstance(engine, Engine) else get_engine(engine, load_config())
    eng.prepare_home(AGENT_HOME, WORKSPACE, mcp_url)
    prepare_repo()
    # Start with empty memory files the first time; the agent fills them in.
    (MEMORY / "notes").mkdir(parents=True, exist_ok=True)
    for name, heading in [("instructions.md", "# Standing orders"), ("index.md", "# Memory index")]:
        if not (MEMORY / name).exists():
            (MEMORY / name).write_text(heading + "\n")


def _active_registry(config: dict) -> dict:
    """Load the shared agent registry from data/agents.json, or from ADMIN_URL
    in services that don't mount harness-data (like web/sites.py)."""
    from harness import registry
    if registry.REGISTRY_PATH.exists():
        return registry.load_registry()
    admin_url = config.get("ADMIN_URL")
    if admin_url:
        import urllib.request
        try:
            with urllib.request.urlopen(f"{admin_url.rstrip('/')}/api/agents", timeout=3.0) as resp:
                data = json.loads(resp.read().decode())
                if isinstance(data, dict) and isinstance(data.get("agents"), dict):
                    return data
        except Exception:
            pass
    return registry.load_registry()


def resolve_target(agent_name=None, role=None, engine=None, model=None,
                   system=APPEND_SYSTEM_PROMPT, extra=()):
    """Resolve (Engine, concrete_model, system_prompt, extra_args, profile_name)
    from a named agent in data/agents.json, a role default ('chat', 'dream',
    'commit', 'timer', 'heavy'), or direct engine/model overrides."""
    config = load_config()
    reg = _active_registry(config)
    agents = reg.get("agents") or {}
    defaults = reg.get("defaults") or {}
    profile = None
    profile_name = None

    lookup = agent_name or (model if (model and not engine and ":" not in model) else None)
    if lookup:
        candidate = agents.get(lookup.strip().lower())
        if candidate and candidate.get("enabled", True):
            profile, profile_name = candidate, lookup.strip().lower()

    # 2. Otherwise fall back to the configured default agent for `role` (or chat).
    if profile is None and not engine and (not model or model in ("default", "chat", "heavy", "dream", "commit", "timer", "sonnet", "opus")):
        effective_role = role or ("heavy" if model in ("heavy", "opus") else (model if model in ("chat", "dream", "commit", "timer") else "chat"))
        default_name = defaults.get(effective_role) or defaults.get("chat")
        candidate = agents.get(default_name) if default_name else None
        if candidate and candidate.get("enabled", True):
            profile, profile_name = candidate, default_name

    if profile is not None:
        use_profile = not model or model == profile_name or model in ("default", "chat", "heavy", "dream", "commit", "timer", "sonnet", "opus")
        selected = profile["model"] if use_profile else model
        if selected == "default" and (role == "heavy" or model in ("heavy", "opus")):
            selected = "heavy"
        eng, resolved_model = resolve_engine_and_model(
            engine=engine or profile["engine"],
            model=selected,
            config=config,
        )
        combined_system = system
        if profile.get("system_prompt"):
            combined_system = (system + "\n\n" + profile["system_prompt"]).strip() if system else profile["system_prompt"]
        combined_extra = tuple(profile.get("extra_args") or ()) + tuple(extra)
        return eng, resolved_model, combined_system, combined_extra, profile_name

    eng, resolved_model = resolve_engine_and_model(engine=engine, model=model, config=config)
    return eng, resolved_model, system, tuple(extra), None


def run_agent(prompt, session_id=None, more_messages=lambda: [], model=None,
              engine=None, agent_name=None, role=None, tools=TOOLS,
              system=APPEND_SYSTEM_PROMPT, harness=True, fork=False,
              disallowed_tools=(), extra=(), on_event=None,
              timeout=1800, cancelled=lambda: False):
    """Run one turn on the resolved agent/engine/model. session_id=None starts a
    new session, otherwise resumes it.
    timeout: seconds before the run is stopped. cancelled(): checked about once
    a second; True stops the run (a job the agent cancelled).

    on_event receives normalized events:
      - {"type": "tool_use", "name": str, "input": dict}
      - {"type": "usage", "context_tokens": int}
      - {"type": "result", "session_id": str, "text": str, "is_error": bool, ...}
    """
    eng, resolved_model, effective_system, effective_extra, profile_name = resolve_target(
        agent_name=agent_name, role=role, engine=engine, model=model, system=system, extra=extra
    )
    effective_session = session_id if (not fork or eng.supports_fork()) else None
    command = eng.build_command(
        session_id=effective_session,
        model=resolved_model,
        tools=tools,
        system=effective_system,
        harness=harness,
        fork=fork and eng.supports_fork(),
        disallowed_tools=tuple(disallowed_tools),
        extra=effective_extra,
        mcp_url=MCP_URL,
    )

    host, port = RUNNER.split(":")
    sock = socket.create_connection((host, int(port)))
    stdin, stdout = sock.makefile("w"), sock.makefile("r")
    stdin.write(json.dumps({"engine": eng.name, "args": command, "mcp_url": MCP_URL}) + "\n")
    stdin.flush()

    def send(text):
        stdin.write(json.dumps(eng.format_user_message(text)) + "\n")
        stdin.flush()

    lines = queue.Queue()

    def read_stdout():
        for line in iter(stdout.readline, ""):
            lines.put(line)
        lines.put(None)  # process exited

    threading.Thread(target=read_stdout, daemon=True).start()

    def hang_up():
        # The runner kills the CLI when we hang up. shutdown() first: close()
        # alone waits for the makefile() streams, so the runner never notices.
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()

    initial = eng.format_initial_prompt(prompt, session_id=effective_session, system=effective_system)
    try:
        results, context_tokens = _run_loop(initial, eng, send, lines, stdin, more_messages,
                                            cancelled, on_event, timeout)
    finally:
        hang_up()  # every way out, errors included: a run never outlives its caller

    if not results:
        raise RuntimeError(f"{eng.name} exited without a result")
    if results[-1].get("is_error"):
        error = results[-1].get("error") or results[-1].get("text") or "unknown agent error"
        if effective_session and eng.session_not_found(error):
            print(f"agent ({eng.name}): session not found, starting a new one")
            return run_agent(prompt, None, more_messages, model, engine, agent_name, role,
                             tools, system, harness, fork, disallowed_tools, extra, on_event,
                             timeout, cancelled)
        raise RuntimeError(error)
    return {
        "text": "\n\n".join(r["text"] for r in results if r.get("text")),
        "session_id": results[-1]["session_id"],
        "agent": profile_name,
        "engine": eng.name,
        "model": resolved_model,
        "cost_usd": sum(r.get("cost_usd", 0.0) for r in results),
        "input_tokens": sum(r.get("input_tokens", 0) for r in results),
        "output_tokens": sum(r.get("output_tokens", 0) for r in results),
        "context_tokens": context_tokens,
    }


def _run_loop(initial_prompt, eng, send, lines, stdin, more_messages, cancelled, on_event, timeout):
    """Send the prompt, feed in steering messages, read normalized events until exit."""
    send(initial_prompt)
    results, last_check, deadline, stdin_open = [], 0, time.monotonic() + timeout, True
    context_tokens = 0
    stop = None
    while True:
        if time.time() - last_check >= 1:
            if stdin_open and eng.streaming_input:
                for text in more_messages():
                    send(text)
            if stdin_open and cancelled():
                stop = "cancelled"
            last_check = time.time()
        if time.monotonic() > deadline:
            stop = f"timed out after {timeout // 60} minute{'' if timeout // 60 == 1 else 's'}"
        if stop:
            raise RuntimeError(stop)
        try:
            line = lines.get(timeout=0.2)
        except queue.Empty:
            continue
        if line is None:
            break
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        for event in eng.parse_event(raw):
            if on_event:
                on_event(event)
            if event["type"] == "usage":
                context_tokens = event["context_tokens"]
            elif event["type"] == "result":
                results.append(event)
                if stdin_open and eng.streaming_input:
                    stdin.write(json.dumps({"type": "close_stdin"}) + "\n")
                    stdin.flush()
                    stdin_open = False
    return results, context_tokens


if __name__ == "__main__":
    print(run_agent(" ".join(sys.argv[1:]) or input("Enter your prompt> ")))

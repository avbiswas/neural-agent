"""The conversation log: every message you send and the agent's reply, one
markdown file a day in history/. The harness writes it and backs it up to its
own GitHub repo (agent-history, or the name you chose) every hour. The agent can read it (it
greps it to recall older conversations) but never change it.

Only the messages, never tool calls. Any saved secret is masked first.
"""
import os
import subprocess
from datetime import datetime
from pathlib import Path

from harness import github

HISTORY = Path(__file__).parents[1] / "agent" / "history"
SECRETS = Path(os.environ.get("SECRETS_DIR", "/run/agent-secrets"))


def mask(text):
    """Replace the value of every saved secret, and of the Claude login, with ***."""
    login = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")  # the agent's terminal can see it (bin/claude)
    if len(login) >= 6:
        text = text.replace(login, "***")
    if SECRETS.is_dir():
        for path in SECRETS.iterdir():
            value = path.read_text().strip()
            if len(value) >= 6:
                text = text.replace(value, "***")
    return text


def log(where, message, reply):
    """Append one exchange. where: 'telegram', 'cli', 'site chat: <site> · opus'..."""
    now = datetime.now()
    HISTORY.mkdir(parents=True, exist_ok=True)
    entry = f"\n## {now:%H:%M} · {where}\n\n**You:** {message}\n\n**Agent:** {reply}\n"
    with open(HISTORY / f"{now:%Y-%m-%d}.md", "a") as file:
        file.write(mask(entry))


def log_sent(job, text, by="a scheduled job"):
    """A message a timer or site run sent the person (send_message).
    The chat never saw it, so it's logged here for the agent to look up."""
    now = datetime.now()
    HISTORY.mkdir(parents=True, exist_ok=True)
    entry = f"\n## {now:%H:%M} · sent by {by}\n\n**Job:** {job[:300]}\n\n**Agent:** {text}\n"
    with open(HISTORY / f"{now:%Y-%m-%d}.md", "a") as file:
        file.write(mask(entry))


def git(*args):
    return subprocess.run(["git", "--git-dir", str(HISTORY / ".git"), "--work-tree", str(HISTORY), *args],
                          capture_output=True, text=True)


def prepare_repo():
    """Create the log's repo the first time."""
    HISTORY.mkdir(parents=True, exist_ok=True)
    if not (HISTORY / ".git").exists():
        git("init", "-q", "-b", "main")
        git("config", "user.name", "harness")
        git("config", "user.email", "harness@localhost")


def backup():
    """Commit the log and push it to its repo. Says how it went."""
    prepare_repo()
    git("add", "-A")
    if git("diff", "--cached", "--quiet").returncode:  # something new
        git("commit", "-q", "-m", f"Conversations up to {datetime.now():%Y-%m-%d %H:%M}")
    if git("rev-parse", "HEAD").returncode:
        return "nothing to back up yet"
    app = github.load_app()
    if not app:
        return "not backed up (GitHub isn't connected: see github.py)"
    _, repo = github.pick_repos(app)
    if not repo:
        return "not backed up (which repo is the chat log? run ./setup)"
    return github.push(app, HISTORY / ".git", repo)

"""Is a newer version of the harness on GitHub, and what does it bring?

The computer's copy of the code (bin/update) writes the installed commit to
updates/version; we compare it with GitHub's main. The commit messages are the
release notes. Used by the agent's check_for_update tool (mcp_server.py) and
by the scheduler's check every few hours.
"""
import json
import urllib.error
import urllib.request
from pathlib import Path

UPDATES = Path(__file__).parents[1] / "updates"  # ./updates on the computer
REPO = "avbiswas/neural-agent"


class Unknown(Exception):
    """We can't tell (no version file, GitHub unreachable, a local build)."""


def check(since="version", until="main"):
    """{"installed", "latest", "commits": [{"sha", "subject", "body"}]}, oldest first.
    No commits: up to date. check("previous", installed) is what the last update brought."""
    try:
        installed = (UPDATES / since).read_text().strip()
        if until != "main":
            until = (UPDATES / until).read_text().strip()
    except OSError:
        raise Unknown("can't tell which version is installed: the person should run bin/update once")
    url = f"https://api.github.com/repos/{REPO}/compare/{installed}...{until}"
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
        data = json.load(urllib.request.urlopen(request, timeout=20))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise Unknown(f"the installed version ({installed[:7]}) isn't on GitHub (a local build): "
                          "updating would replace it with GitHub's main")
        raise Unknown(f"GitHub said {error.code}")
    except OSError as error:
        raise Unknown(f"couldn't reach GitHub ({error})")
    commits = []
    for c in data["commits"]:
        subject, _, body = c["commit"]["message"].partition("\n")
        body = "\n".join(line for line in body.strip().splitlines() if not line.startswith("Co-Authored-By"))
        commits.append({"sha": c["sha"], "subject": subject, "body": body.strip()})
    latest = commits[-1]["sha"] if commits else installed
    return {"installed": installed, "latest": latest, "commits": commits}


def notes(info):
    """The release notes: every new commit, newest first, with its explanation."""
    return "\n\n".join(f"- {c['subject']}" + (f"\n  {c['body'][:800]}".replace("\n", "\n  ") if c["body"] else "")
                       for c in reversed(info["commits"][-30:]))

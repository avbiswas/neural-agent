"""GitHub access through a GitHub App that you own: the way Vercel or a CI
service connects to your repos. You pick which repos it may use, on GitHub.
The app's private key stays with the harness (data/, which the agent never
sees); when the harness needs GitHub, it mints a token that lasts one hour and
reaches only the repos and permissions it asks for.

One-time setup: create the app, then install it on your repos. ./setup does
this step for you (see onboarding/wizard.py); on its own:

    uv run python -m harness.github     # then open http://localhost:8090/github
"""
import html
import http.server
import json
import os
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import jwt

APP_FILE = Path(__file__).parents[1] / "data" / "github-app.json"  # the app's id and private key
PORT = 8090                                          # inside the container
SETUP_URL = f"http://localhost:{os.environ.get('SETUP_PORT', PORT)}"  # in your browser
DEFAULT_REPOS = ("agent-workspace", "agent-history")  # suggested names: (its files, your conversations)


def api(method, path, token=None, body=None):
    """Call the GitHub REST API and return the JSON reply."""
    request = urllib.request.Request(
        "https://api.github.com" + path, method=method,
        data=json.dumps(body or {}).encode() if method != "GET" else None,
        headers={"Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 **({"Authorization": f"Bearer {token}"} if token else {})})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def load_app():
    """The app, once setup has created and installed it (else None)."""
    app = json.loads(APP_FILE.read_text()) if APP_FILE.exists() else {}
    return app if "installation_id" in app else None


def save_app(app):
    APP_FILE.parent.mkdir(parents=True, exist_ok=True)
    APP_FILE.write_text(json.dumps(app, indent=2))
    APP_FILE.chmod(0o600)
    if os.getuid() == 0:  # written by ./setup (root): hand it to the harness's user
        os.chown(APP_FILE, 1000, 1000)


def app_jwt(app):
    """A short JWT, signed with the app's private key: proves which app we are."""
    now = int(time.time())
    return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": app["client_id"]}, app["pem"], algorithm="RS256")


def token(app, repos=None, permissions=None):
    """An installation token: valid one hour, for these repos and permissions
    only (or everything the installation has). GitHub swaps the app's JWT for it."""
    limits = {"repositories": repos, "permissions": permissions}
    reply = api("POST", f"/app/installations/{app['installation_id']}/access_tokens", app_jwt(app),
                {key: value for key, value in limits.items() if value})
    return reply["token"]


def connect_existing(client_id, pem):
    """Use an app you already have (say, moving your agent to a new server):
    its Client ID and a new private key from its settings page. Returns None
    when it's connected, else what's wrong."""
    app = {"client_id": client_id.strip(), "pem": pem.strip() + "\n"}
    try:
        signed = app_jwt(app)
    except Exception:
        return "That isn't a private key. Paste the whole .pem file, from -----BEGIN to -----END ... KEY-----."
    try:
        info = api("GET", "/app", signed)
        installations = api("GET", "/app/installations", signed)
    except urllib.error.HTTPError:
        return "GitHub didn't accept that Client ID with that key. Check both: the key must be one of this app's."
    if not installations:
        return f"The app isn't installed. Install it on your repos: https://github.com/apps/{info['slug']}/installations/new"
    owner = info["owner"]["login"]
    installation = next((i for i in installations if i["account"]["login"] == owner), installations[0])
    save_app({"id": info["id"], "client_id": app["client_id"], "slug": info["slug"],
              "owner": installation["account"]["login"], "pem": app["pem"], "installation_id": installation["id"]})
    return None


def installed(app):
    """The names of the repos you gave the app."""
    return [r["name"] for r in api("GET", "/installation/repositories?per_page=100", token(app))["repositories"]]


def guess_repos(names, saved=(None, None)):
    """(workspace repo, chat-log repo) out of these repos: the saved choice if
    they're still there, else the chat log is the one whose name ends in
    -history or -chats, and the workspace the one ending in -workspace (or
    the one other repo)."""
    if all(name in names for name in saved):
        return saved
    history = next((name for name in names if name.endswith(("-history", "-chats"))), None)
    others = [name for name in names if name != history]
    named = [name for name in others if name.endswith("-workspace")]
    workspace = (saved[0] if saved[0] in others else named[0] if named
                 else others[0] if len(others) == 1 else None)
    return workspace, history


def pick_repos(app):
    """(workspace repo, chat-log repo): the ones you chose in setup. For an app
    set up before setup asked: guessed from the repos you gave it."""
    if app.get("history_repo"):
        return app.get("backup_repo"), app["history_repo"]
    return guess_repos(installed(app), (app.get("backup_repo"), None))


def set_repos(workspace, history):
    """Back up to these repos from now on."""
    save_app({**json.loads(APP_FILE.read_text()), "backup_repo": workspace, "history_repo": history})


def repos_settings(app):
    """Where on GitHub to change which repos the app may use."""
    return f"https://github.com/settings/installations/{app['installation_id']}"


def push(app, git_dir, repo):
    """Push main from one of the harness's own repos to <you>/<repo>, and say
    how it went. Never forced: if history was rewritten, GitHub refuses."""
    try:
        repo_token = token(app, [repo], {"contents": "write"})
    except urllib.error.HTTPError as error:
        return f"GitHub refused a token for {repo} ({error.code}). Is the app installed on it?"
    url = f"https://x-access-token:{repo_token}@github.com/{app['owner']}/{repo}.git"
    result = subprocess.run(["git", "--git-dir", str(git_dir), "push", "--porcelain", url, "main"],
                            capture_output=True, text=True)
    if result.returncode == 0:
        return "already backed up" if "[up to date]" in result.stdout else f"pushed to {repo}"
    if "rejected" in result.stdout + result.stderr:
        return f"not pushed: {repo} has commits we don't (was history rewritten?)"
    return "not pushed: " + (result.stderr.strip().replace(repo_token, "***") or "push failed")


# --- one-time setup: GitHub's "app manifest" flow ---------------------------
# 1. Our page posts a manifest (the app's settings) to GitHub.
# 2. You click "Create GitHub App"; GitHub sends you back to /created?code=...
# 3. We swap the code for the app's id and private key, then send you on to
#    install the app. GitHub sends you back to /installed?installation_id=...

STATE = secrets.token_urlsafe(16)  # proves the redirect answers our own request
MANIFEST = {
    "name": f"agent-{secrets.token_hex(3)}",  # app names are global: rename it if you like
    "description": "My always-on agent's access to my repos.",
    "url": SETUP_URL,
    "redirect_url": f"{SETUP_URL}/created",
    "setup_url": f"{SETUP_URL}/installed",
    "public": False,                           # only your account can install it
    "default_permissions": {"contents": "write", "metadata": "read"},
    "hook_attributes": {"url": "https://example.com/", "active": False},  # no webhooks
}
# The button that starts it: a form that posts the manifest to GitHub.
APP_FORM = f"""<form method="post" action="https://github.com/settings/apps/new?state={STATE}" target="_blank">
<input type="hidden" name="manifest" value="{html.escape(json.dumps(MANIFEST))}">
<button>Create GitHub App</button></form>"""
NEW_REPO = "https://github.com/new?name={}&visibility=private"  # GitHub's form, filled in


# What the two repos are, and how to get them (the setup page and the wizard's step).
REPOS_HELP = f"""<p>Your agent backs up to two private repos on GitHub:</p>
<ul><li><b>Its files and memory</b>: notes, pages, scripts and schedules.</li>
<li><b>Your conversations</b>: the chat log, one file a day.</li></ul>
<ol><li>Starting fresh? Create two empty private repos (no README), say
<a href="{NEW_REPO.format(DEFAULT_REPOS[0])}" target="_blank">{DEFAULT_REPOS[0]}</a> and
<a href="{NEW_REPO.format(DEFAULT_REPOS[1])}" target="_blank">{DEFAULT_REPOS[1]}</a>.
Moving your agent here? Use the two it already backs up to.</li>
<li>Create a private GitHub App for your agent. GitHub then asks which repos it
may use: pick <b>Only select repositories</b> and those two. You say which is
which after that.</li></ol>"""
SETUP_PAGE = f"""<!doctype html><title>Connect GitHub</title>
<body style="font: 16px system-ui; max-width: 36em; margin: 4em auto">
<h1>Connect your agent to GitHub</h1>{REPOS_HELP}{APP_FORM}"""


class Setup(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        if url.path == "/github":
            self.reply(200, SETUP_PAGE)
        elif url.path == "/created" and query.get("state") == STATE:
            app = api("POST", f"/app-manifests/{query['code']}/conversions")
            save_app({"id": app["id"], "client_id": app["client_id"], "slug": app["slug"],
                      "owner": app["owner"]["login"], "pem": app["pem"]})
            print(f"github: created app {app['slug']}")
            self.send_response(302)
            self.send_header("Location", f"https://github.com/apps/{app['slug']}/installations/new")
            self.end_headers()
        elif url.path == "/installed" and "installation_id" in query:
            app = {**json.loads(APP_FILE.read_text()), "installation_id": int(query["installation_id"])}
            save_app(app)
            print(f"github: installed on {', '.join(installed(app)) or 'no repos'}.")
            self.reply(200, "<h1>Connected.</h1><p>Close this tab, and go back to setup "
                            "to say which repo is which.</p>")
            if not getattr(self.server, "wizard", False):  # ./setup --web keeps running until Finish
                threading.Thread(target=self.server.shutdown).start()
        else:
            self.reply(400, "Unexpected request. Start again from the first page.")

    def reply(self, status, page):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(page.encode())


def serve():
    """Run the setup page until the app is installed."""
    host = os.environ.get("SETUP_HOST", "127.0.0.1")  # 0.0.0.0 inside Docker
    http.server.HTTPServer((host, PORT), Setup).serve_forever()


if __name__ == "__main__":
    print(f"github: open {SETUP_URL}/github in your browser")
    serve()

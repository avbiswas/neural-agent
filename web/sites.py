"""Serve the agent's sites (agent/sites/) on port 8080, each with a chat
button for talking to the agent about that page.

    uv run python -m web.sites

In Docker the port isn't published: the `tailscale` service serves it at
https://agent.<your-tailnet>.ts.net, so only your own devices can open it.

Site chat: every HTML page gets a chat widget (we add it as we serve the
page, so the agent doesn't have to). It's a conversation of its own, separate
from your main chat: the agent can answer questions about the page, look
things up, run commands and skills, and change the page when you ask. Pick
Sonnet or Opus in the widget.
"""
import functools
import html as html_lib
import http.client
import http.server
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.parse
from pathlib import Path

from harness.agent import WORKSPACE, run_agent
from harness.history import log

SITES = Path(__file__).parents[1] / "agent" / "sites"
SITES.mkdir(parents=True, exist_ok=True)
DATA = SITES.parent / "sites-data"          # what pages save, and the backends table
BACKENDS = DATA / ".backends.json"          # written by harness/backends.py in the runner
RUNNER_HOST = os.environ.get("RUNNER", "127.0.0.1:9000").split(":")[0]
PORT = int(os.environ.get("SITES_PORT", 8080))
PRIVATE = {"site.json", "ai.json", "haiku.json", "server", "node_modules"}  # never served as files, nor dotfiles; compared lowercased
MAX_BODY = 1_000_000                        # one saved entry, in bytes
MAX_UPLOAD = 100_000_000                    # a request to a site's own server
HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade"}
APPEND = threading.Lock()
MAX_MOVE = 1500                             # one message to site AI, in characters
MOVES_A_DAY = int(os.environ.get("SITE_AI_MOVES_A_DAY") or os.environ.get("HAIKU_MOVES_A_DAY") or 1500)
MOVES = DATA / ".site-ai-moves.json"        # {"day", "count"}
MOVES_LOCK = threading.Lock()
HOST = os.environ.get("SITES_HOST", "127.0.0.1")  # 0.0.0.0 inside Docker; compose publishes it on 127.0.0.1

WIDGET = (Path(__file__).parent / "site_chat.js").read_text()
SDK = (Path(__file__).parent / "site_sdk.js").read_text()  # window.site: save, load, notify
MAP = (Path(__file__).parent / "site_map.js").read_text()  # the sitemap: search every site from any page
CHAT_TOOLS = "Read,Edit,Write,Grep,Glob,WebSearch,WebFetch,Bash,Skill"  # no timers, messages or subagents
# Paths as the runner sees them: a site chat must not touch memory or instructions.
KEEP_OUT = [f"{tool}(/{WORKSPACE}/{path})" for tool in ("Edit", "Write")
            for path in ("memory/**", "CLAUDE.md")]
CHAT_PROMPT = """\
You're chatting with the person in a panel on one of their private web pages, \
which you (their assistant) made. Your purpose here is helping with THIS page: \
explaining it, answering questions about what's on it, and changing it when \
they ask (its files, its folder, its keywords meta tags). This is a side \
conversation, separate from their main chat; for anything unrelated to the \
page, point them there.

You have the shell, the web and skills: use them for the page's sake, like \
fetching data it shows, running or fixing its backend (site.json, server/), \
installing what it needs, or checking that a change works. Keep your changes \
inside the page's folder, and never edit memory/ or CLAUDE.md. Pages have \
window.site (save/load entries, get/set shared state, ai for sandboxed structured AI sessions (roles in ai.json), notify to wake the main \
agent): see the sites skill if a change needs it.

After a change, say in a sentence what you changed: they get a button to \
reload the page. Keep answers short and conversational, like chat messages."""
chats = {}  # chat id (given to the browser) -> {"session", "model", "history"}


def status(event):
    """A short line about what the agent is doing, from a normalized tool_use event."""
    if event["type"] != "tool_use":
        return None
    name, args = event["name"], event["input"]
    raw_path = args.get("file_path") or args.get("Path") or args.get("TargetFile") or ""
    file = Path(raw_path).name if raw_path else ""
    cmd = args.get("description") or args.get("command") or args.get("CommandLine") or ""
    return {
        "Read": f"Reading {file}", "view_file": f"Reading {file}", "read_file": f"Reading {file}",
        "Edit": f"Editing {file}", "edit_file": f"Editing {file}", "replace_file_content": f"Editing {file}",
        "multi_replace_file_content": f"Editing {file}",
        "Write": f"Writing {file}", "write_file": f"Writing {file}", "write_to_file": f"Writing {file}",
        "Grep": "Searching the page", "grep_search": "Searching the page",
        "Glob": "Looking at the files", "find_by_name": "Looking at the files", "list_dir": "Looking at the files",
        "WebSearch": f"Searching the web: {args.get('query', '')}",
        "search_web": f"Searching the web: {args.get('query', '')}",
        "WebFetch": f"Opening {args.get('url', '')}",
        "read_url_content": f"Opening {args.get('Url', '')}",
        "Bash": f"Running: {cmd[:80]}", "run_command": f"Running: {cmd[:80]}",
        "Skill": f"Using the {args.get('skill', '')} skill",
    }.get(name, f"Using {name}")


def meta(html, name):
    tag = re.search(rf'<meta\s+name="{name}"\s+content="(.*?)"', html, re.S | re.I)
    return html_lib.unescape(tag.group(1).strip()) if tag else ""


def plain(fragment):
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def site_index():
    """Every site, for the sitemap: its title, description, keywords and folder
    (from <meta> tags in index.html), headings, comments and some of its text."""
    out = []
    for folder in sorted(SITES.iterdir()):
        index = folder / "index.html"
        if folder.name.startswith(".") or not (index.exists() or (folder / "site.json").exists()):
            continue
        html = index.read_text(errors="ignore") if index.exists() else ""
        title = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        out.append({
            "name": folder.name,
            "url": f"/{folder.name}/",
            "title": plain(title.group(1)) if title else folder.name,
            "description": meta(html, "description"),
            "keywords": [k.strip() for k in meta(html, "keywords").split(",") if k.strip()],
            "folder": meta(html, "folder").strip("/"),
            "headings": [{"text": plain(text), "id": (re.search(r'id="([^"]+)"', attrs) or [None, None])[1]}
                         for attrs, text in re.findall(r"<h[1-3]([^>]*)>(.*?)</h[1-3]>", body, re.S | re.I)][:40],
            "comments": [c for c in (plain(c) for c in re.findall(r"<!--(.*?)-->", html, re.S)) if c][:20],
            "text": plain(re.sub(r"<!--.*?-->", " ", body))[:3000],
            "updated": last_change(folder),
        })
    return out


SITEMAP_PAGE = b"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>All sites</title>
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0"><script src="/_map.js" data-page></script></body></html>"""


def last_change(folder):
    """When anything in a site's folder last changed (to offer a reload)."""
    return max((p.stat().st_mtime for p in folder.rglob("*") if p.is_file()), default=0)


class Sites(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/_chat.js":
            return self.reply(WIDGET.encode(), "text/javascript")
        if self.path == "/_site.js":
            return self.reply(SDK.encode(), "text/javascript")
        if self.path == "/_map.js":
            return self.reply(MAP.encode(), "text/javascript")
        if self.path == "/_sites.json":
            return self.reply(json.dumps(site_index()).encode(), "application/json")
        if self.path.split("?")[0] == "/":
            return self.reply(SITEMAP_PAGE, "text/html; charset=utf-8")
        if self.saved_data() or self.backend():
            return
        if self.private():
            return self.send_error(404)
        path = Path(self.translate_path(self.path))
        if path.is_dir() and self.path.split("?")[0].endswith("/"):
            path = path / "index.html"
        if path.suffix == ".html" and path.is_file():
            # The page as written, plus the SDK (first in <head>, so the page's own
            # scripts can use window.site) and our chat widget (at the end).
            page = path.read_bytes()
            head = re.search(rb"<head[^>]*>", page, re.I) or re.search(rb"<html[^>]*>", page, re.I)
            at = head.end() if head else 0
            page = (page[:at] + b'<script src="/_site.js"></script>' + page[at:]
                    + b'\n<script src="/_chat.js"></script><script src="/_map.js"></script>\n')
            return self.reply(page, "text/html; charset=utf-8")
        if path.is_file() and self.headers.get("Range"):
            return self.ranged(path)
        super().do_GET()  # everything else as is (and /folder -> /folder/ redirects)

    def do_HEAD(self):
        if not self.backend():
            self.send_error(404) if self.private() else super().do_HEAD()

    def private(self):
        """site.json, dotfiles, server/ and node_modules/ are never served as files.
        Judged on the path as it will be opened, so encodings and #... don't get round it."""
        try:
            parts = Path(self.translate_path(self.path)).relative_to(SITES).parts
        except ValueError:
            return True
        return any(p.startswith(".") or p.lower() in PRIVATE for p in parts)

    def body(self, limit=MAX_BODY):
        """The request body, or None after replying with an error."""
        if self.headers.get("Transfer-Encoding"):
            self.send_error(411, "Send a Content-Length")
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= limit:
            self.send_error(413 if length > limit else 400)
            return None
        return self.rfile.read(length)

    def json_body(self):
        raw = self.body()
        if raw is None:
            return None, False
        try:
            return json.loads(raw or b"null"), True
        except ValueError:
            self.send_error(400, "Send JSON")
            return None, False

    def end_headers(self):
        if "download" in self.path.partition("?")[2].split("&"):
            name = Path(self.path.split("?")[0]).name
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Accept-Ranges", "bytes")
        super().end_headers()

    def ranged(self, path):
        """Part of a file, so audio and video can seek (iPhones need it to play at all)."""
        size = path.stat().st_size
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers["Range"].strip())
        if not match or not any(match.groups()):
            return super().do_GET()
        start, end = match.groups()
        start, end = (int(start), int(end or size - 1)) if start else (size - int(end), size - 1)
        start, end = max(start, 0), min(end, size - 1)
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            return self.end_headers()
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(str(path)))
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with path.open("rb") as file:
            file.seek(start)
            left = end - start + 1
            while left and (chunk := file.read(min(left, 1 << 16))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def saved_data(self):
        """/<site>/_data/<name>: POST adds a JSON entry, GET lists them.
        /<site>/_state/<name>: one JSON document, GET reads it, POST replaces it."""
        match = re.fullmatch(r"/([a-z0-9][a-z0-9_-]*)/_(data|state)/([a-z0-9][a-z0-9_-]*)", self.path.split("?")[0])
        if not match:
            return False
        site, kind, name = match.groups()
        if not (SITES / site).is_dir():
            self.send_error(404)
            return True
        if kind == "state":
            return self.state(DATA / site / f"{name}.json")
        file = DATA / site / f"{name}.jsonl"
        if self.command == "POST":
            data, ok = self.json_body()
            if not ok:
                return True
            file.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "data": data}) + "\n"
            with APPEND, file.open("a") as out:  # one entry at a time: lines never interleave
                out.write(line)
            self.reply(b'{"ok": true}', "application/json")
        else:
            entries = []
            for line in file.read_text().splitlines() if file.exists() else []:
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    pass  # a damaged line (say, hand-edited) doesn't break the rest
            self.reply(json.dumps(entries).encode(), "application/json")
        return True

    def state(self, file):
        if self.command != "POST":
            self.reply(file.read_bytes() if file.exists() else b"null", "application/json")
            return True
        data, ok = self.json_body()
        if not ok:
            return True
        file.parent.mkdir(parents=True, exist_ok=True)
        temp = file.with_name(f".{file.name}.{time.time_ns()}.tmp")
        temp.write_text(json.dumps(data))
        temp.replace(file)  # all or nothing: a reader never sees half a document
        self.reply(b'{"ok": true}', "application/json")
        return True

    def notify(self):
        """/<site>/_notify: the page tells the agent something happened.
        harness/scheduler.py picks these up and wakes the agent."""
        match = re.fullmatch(r"/([a-z0-9][a-z0-9_-]*)/_notify", self.path.split("?")[0])
        if not match:
            return False
        site = match.group(1)
        if not (SITES / site).is_dir():
            self.send_error(404)
            return True
        body, ok = self.json_body()
        if not ok:
            return True
        if not isinstance(body, dict) or "message" not in body:
            self.send_error(400, 'Send {"message": "...", "data": ...}')
            return True
        message = str(body["message"])[:2000]
        folder = DATA / ".inbox" / site
        folder.mkdir(parents=True, exist_ok=True)
        note = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "message": message, "data": body.get("data")}
        name = f"{time.time_ns()}.json"
        (folder / f".{name}.tmp").write_text(json.dumps(note))
        (folder / f".{name}.tmp").replace(folder / name)  # the scheduler only ever sees whole notes
        self.reply(b'{"ok": true}', "application/json")
        return True

    def site_ai(self):
        """/<site>/_ai (or legacy /<site>/_haiku):
        {"role", "session"?, "message"?, "agent"?, "model"?} -> {"session", "tool", "args"}.
        A structured AI turn for an interactive site (harness/site_ai.py, in the runner)."""
        match = re.fullmatch(r"/([a-z0-9][a-z0-9_-]*)/_(?:ai|haiku)", self.path.split("?")[0])
        if not match:
            return False
        site = match.group(1)
        roles = None
        for filename in ("ai.json", "haiku.json"):
            try:
                roles = json.loads((SITES / site / filename).read_text())
                break
            except (OSError, ValueError):
                continue
        if not isinstance(roles, dict):
            self.send_error(404)
            return True
        body, ok = self.json_body()
        if not ok:
            return True
        message = body.get("message") if isinstance(body, dict) else None
        agent_override = body.get("agent") if isinstance(body, dict) else None
        model_override = body.get("model") if isinstance(body, dict) else None
        if not isinstance(body, dict) or str(body.get("role")) not in roles or not (
                message is None or isinstance(message, str) and 0 < len(message) <= MAX_MOVE) or not (
                agent_override is None or isinstance(agent_override, str) and len(agent_override) <= 100) or not (
                model_override is None or isinstance(model_override, str) and len(model_override) <= 100):
            self.send_error(400, f"Send a role and a message of up to {MAX_MOVE} characters")
            return True
        if message and not self.count_move():
            self.send_error(429, "That is all for today")
            return True
        request = {
            "type": "site_ai",
            "site": site,
            "role": str(body["role"]),
            "session": body.get("session"),
            "message": message,
            "agent": agent_override,
            "model": model_override,
        }
        try:
            with socket.create_connection((RUNNER_HOST, 9000), timeout=65) as conn:
                conn.sendall((json.dumps(request) + "\n").encode())
                answer = json.loads(conn.makefile().readline())
        except (OSError, ValueError):
            answer = {"error": "failed"}
        if "error" in answer:
            self.send_error(410 if answer["error"] == "gone" else 502, "Site AI did not answer")
            return True
        self.reply(json.dumps(answer).encode(), "application/json")
        return True

    def count_move(self):
        with MOVES_LOCK:
            today = time.strftime("%F")
            try:
                used = json.loads(MOVES.read_text())
                count = int(used["count"]) if used["day"] == today else 0
            except (OSError, ValueError, KeyError, TypeError):
                count = 0
            if count >= MOVES_A_DAY:
                return False
            MOVES.write_text(json.dumps({"day": today, "count": count + 1}))
            return True

    def backend(self):
        """Forward to the site's own server, if it has one for this path."""
        site = self.path.lstrip("/").split("/")[0].split("?")[0]
        try:
            info = json.loads(BACKENDS.read_text()).get(site)
        except (OSError, ValueError):
            return False
        rest = self.path[len(site) + 1:]
        if not info or not (info["routes"] == "all" or rest == "/api" or rest.startswith(("/api/", "/api?"))):
            return False
        if self.cross_site():  # no other website can post to a site's server
            self.send_error(403, "Cross-site request")
            return True
        body = self.body(limit=MAX_UPLOAD)
        if body is None:
            return True
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        headers["X-Forwarded-Prefix"] = f"/{site}"  # Host stays the browser's: redirects point back here
        try:
            upstream = http.client.HTTPConnection(RUNNER_HOST, info["port"], timeout=600)
            upstream.request(self.command, self.path, body, headers)  # the full path: apps use BASE_PATH
            response = upstream.getresponse()
        except OSError:
            self.send_error(502, f"The {site} server isn't running (see sites-data/{site}/backend.log)")
            return True
        self.send_response_only(response.status, response.reason)
        for key, value in response.getheaders():
            if key.lower() not in HOP_BY_HOP:
                self.send_header(key, value)
        self.send_header("Connection", "close")
        super(http.server.SimpleHTTPRequestHandler, self).end_headers()
        self.close_connection = True
        try:
            while chunk := response.read1(1 << 16):  # stream as it comes (server-sent events work)
                self.wfile.write(chunk)
                self.wfile.flush()
        except OSError:
            pass  # the browser went away
        finally:
            upstream.close()
        return True

    do_PUT = do_PATCH = do_DELETE = do_OPTIONS = lambda self: self.backend() or self.send_error(404)

    def cross_site(self):
        """A write sent by some other website the person has open (the browser says so)."""
        return (self.command not in ("GET", "HEAD", "OPTIONS")
                and self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"))

    def do_POST(self):
        # Our endpoints take JSON only. A browser won't send that from another
        # website without asking first, and we never say yes, so no other site
        # can post here, wake the agent or drive the site chat.
        ours = self.path == "/_chat" or re.search(r"^/[^/]+/_(data|state|notify|ai|haiku)(/|$|\?)", self.path)
        if ours and self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self.send_error(415, "Send JSON (Content-Type: application/json)")
        if self.path != "/_chat":
            return self.saved_data() or self.notify() or self.site_ai() or self.backend() or self.send_error(404)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = "opus" if body.get("model") == "opus" else "sonnet"
        site = body["page"].strip("/").split("/")[0]
        folder = SITES / site
        if not site or site.startswith(".") or not folder.is_dir():
            return self.send_error(400, "Chat works on a site's pages")
        chat_id = body.get("chat") if body.get("chat") in chats else secrets.token_urlsafe(12)
        chat = chats.setdefault(chat_id, {"session": None, "model": model, "history": []})

        if chat["session"] and chat["model"] == model:
            prompt = body["message"]  # same conversation, same model: just continue
        else:
            # A new session: the first message, or a switch of model (a session
            # stays on one model). Tell it which page, and what was said so far.
            page = f"sites/{body['page'].lstrip('/')}" + ("index.html" if body["page"].endswith("/") else "")
            earlier = "\n\n".join(f"Person: {q}\nYou: {a[:1500]}" for q, a in chat["history"][-3:])
            prompt = (f"[Site chat] The person is looking at {page} (its folder: sites/{site}/). "
                      f"Read the page first.\n\n"
                      + (f"[Earlier in this chat, on another model]\n\n{earlier}\n\n" if earlier else "")
                      + f"[Their message]\n\n{body['message']}")
            chat.update(session=None, model=model)

        # Stream the answer as lines of JSON: status updates while it works, then the reply.
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        send = lambda data: (self.wfile.write((json.dumps(data) + "\n").encode()), self.wfile.flush())
        send({"chat": chat_id})
        before = last_change(folder)
        try:
            result = run_agent(prompt, chat["session"], model=model, tools=CHAT_TOOLS,
                               system=CHAT_PROMPT, harness=False,
                               disallowed_tools=KEEP_OUT,
                               on_event=lambda e: (line := status(e)) and send({"status": line}))
            chat["session"] = result["session_id"]
            chat["history"].append((body["message"], result["text"]))
            log(f"site chat: {site} · {model}", body["message"], result["text"])
            send({"reply": result["text"], "changed": last_change(folder) != before})
        except Exception as error:
            send({"reply": f"Something went wrong: {error}", "error": True})


    def reply(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    handler = functools.partial(Sites, directory=SITES)
    print(f"sites: serving agent/sites/ on http://{HOST}:{PORT}")
    http.server.ThreadingHTTPServer((HOST, PORT), handler).serve_forever()

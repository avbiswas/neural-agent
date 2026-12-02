"""The secrets page: where you add, replace and delete the keys your agent may
use (API tokens for Fly, Vercel...). A harness service, not one of the agent's
sites, on its own port, so no page the agent writes can reach it.

    uv run python -m web.secrets_page

In Docker the `tailscale` service serves it at https://agent.<your-tailnet>.ts.net:8443.

It never shows a value, only which secrets exist. The agent asks for missing
ones with a link like /?ask=FLY_API_TOKEN, and uses them through `with-secrets`.
"""
import html
import http.server
import os
import re
import secrets
import urllib.parse
from datetime import datetime
from pathlib import Path

SECRETS = Path(os.environ.get("SECRETS_DIR", "/run/agent-secrets"))  # one file per secret
HOST = os.environ.get("SECRETS_HOST", "127.0.0.1")
NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")   # what an environment variable may be called
FORM_TOKEN = secrets.token_urlsafe(16)          # only forms from this page may change secrets


def page(ask):
    rows = "".join(f"""<tr><td><code>{p.name}</code></td>
        <td>set {datetime.fromtimestamp(p.stat().st_mtime):%d %b %H:%M}</td>
        <td>{field(p.name, "Replace")}</td>
        <td><form method="post"><input type="hidden" name="token" value="{FORM_TOKEN}">
            <input type="hidden" name="delete" value="{p.name}"><button>Delete</button></form></td></tr>"""
        for p in sorted(SECRETS.iterdir()))
    ask = [n for n in ask if NAME.match(n)]
    keep = f'<input type="hidden" name="ask" value="{",".join(ask)}">'
    asked = "".join(f"""<p><b><code>{n}</code></b> <input type="hidden" name="name" value="{n}">
        <input name="value" type="password" placeholder="value" autocomplete="off"></p>""" for n in ask)
    asked = f"""<form method="post"><input type="hidden" name="token" value="{FORM_TOKEN}">{keep}
        {asked}<button>Save</button> <small>(blank ones are skipped)</small></form>""" if ask else ""
    return rf"""<!doctype html><title>Secrets</title>
<body style="font: 15px system-ui; max-width: 50em; margin: 3em auto">
<h1>Secrets</h1>
{f'<h2>Your agent asked for</h2>{asked}' if asked else ''}
<h2>Saved</h2><table cellpadding="6">{rows or '<tr><td>None yet.</td></tr>'}</table>
<h2>Add</h2>
<textarea id="paste" rows="4" style="width:100%; font: 13px monospace"
  placeholder="Paste a .env or .envrc here (NAME=value or export NAME=value)"></textarea>
<form method="post"><input type="hidden" name="token" value="{FORM_TOKEN}">{keep}
<div id="rows"></div>
<button type="button" onclick="addRow()">+ Add row</button> <button>Save all</button></form>
<script>
const rows = document.getElementById("rows");
function addRow(name = "", value = "") {{
  const d = document.createElement("div");
  d.innerHTML = `<input name="name" placeholder="NAME (e.g. MY_API_KEY)" pattern="[A-Z][A-Z0-9_]*">
    <input name="value" type="password" placeholder="value" autocomplete="off">
    <button type="button" onclick="this.parentNode.remove()">✕</button>`;
  d.children[0].value = name; d.children[1].value = value;
  rows.append(d);
}}
document.getElementById("paste").addEventListener("input", e => {{
  const found = [];
  for (const line of e.target.value.split(/\r?\n/)) {{
    const m = line.match(/^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$/);
    if (!m) continue;
    let v = m[2];
    if (/^(["']).*\1$/.test(v)) v = v.slice(1, -1);   // strip matching quotes
    else v = v.replace(/\s+#.*$/, "");                 // strip trailing comment
    found.push([m[1].toUpperCase(), v]);
  }}
  if (!found.length) return;
  rows.innerHTML = "";
  found.forEach(([n, v]) => addRow(n, v));
  e.target.value = "";
}});
addRow();
</script>"""


def field(name, label):
    return f"""<form method="post" style="display:inline"><input type="hidden" name="token" value="{FORM_TOKEN}">
        <input type="hidden" name="name" value="{name}">
        <input name="value" type="password" placeholder="value" autocomplete="off"> <button>{label}</button></form>"""


class Secrets(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        ask = ",".join(query.get("ask", [])).split(",")
        self.reply(page([n for n in ask if n and not (SECRETS / n).exists()]))

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        form = urllib.parse.parse_qs(self.rfile.read(length).decode(), keep_blank_values=True)
        one = lambda k: form.get(k, [""])[0]
        if one("token") != FORM_TOKEN:
            return self.reply("This form is out of date. Reload the page.", 403)
        if NAME.match(one("delete")):
            (SECRETS / one("delete")).unlink(missing_ok=True)
            print(f"secrets: deleted {one('delete')}")
        for name, value in zip(form.get("name", []), form.get("value", [])):
            if NAME.match(name) and value.strip():
                path = SECRETS / name
                path.write_text(value.strip())
                path.chmod(0o600)
                print(f"secrets: saved {name}")   # the name only, never the value
        ask = one("ask")
        self.send_response(303)                       # back to the list
        self.send_header("Location", "/?ask=" + urllib.parse.quote(ask) if ask else "/")
        self.end_headers()

    def reply(self, body, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())


SECRETS.mkdir(parents=True, exist_ok=True)
print(f"secrets: serving on http://{HOST}:8081")
http.server.ThreadingHTTPServer((HOST, 8081), Secrets).serve_forever()

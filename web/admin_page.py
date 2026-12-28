"""Private Admin page: configure named agents (engine, model, persona, extra
CLI args) and set default agents per role (chat, heavy, dream, commit, timer).

    uv run python -m web.admin_page

In Docker, served privately on Tailscale at https://agent.<tailnet>.ts.net:8444
(and locally at http://127.0.0.1:8082 via compose.override.yaml).
"""
import html
import http.server
import json
import os
import secrets
import shlex
import time
import urllib.parse

from harness import agent_sdk, registry, schedules
from harness.agent import run_agent
from harness.engines import ENGINES

HOST = os.environ.get("ADMIN_HOST", "127.0.0.1")
PORT = int(os.environ.get("ADMIN_PORT", "8082"))
FORM_TOKEN = secrets.token_urlsafe(16)

ROLE_DESCRIPTIONS = {
    "chat": "Main Telegram / terminal conversation",
    "heavy": "Default heavy or delegated background work",
    "dream": "Nightly memory review (/dream)",
    "commit": "Hourly workspace review & commit (/commit)",
    "timer": "Default for scheduled jobs & follow-ups",
    "site": "Fast structured AI for interactive sites & games (window.site.ai)",
}


def render_page(flash: str = "", error: str = "") -> str:
    reg = registry.load_registry()
    agents = reg["agents"]
    defaults = reg["defaults"]
    agent_names = sorted(agents.keys())
    enabled_names = [name for name in agent_names if agents[name].get("enabled", True)]
    engines = agent_sdk.runner_engines()
    sched_data = schedules.list_schedules(reg=reg)
    sched_items = sched_data["schedules"]
    sched_summary = sched_data["summary"]
    sched_sources = sched_data["sources"]

    def model_label(cfg):
        info = engines[cfg["engine"]]
        model = cfg["model"]
        if model == "default":
            return f'Default ({info["default_model"]})'
        return info.get("labels", {}).get(model, model)

    timer_default = defaults.get("timer") or defaults.get("chat") or ""

    def target_options(selected: str, *, include_current_if_unlisted: bool = False) -> str:
        sel = (selected or "default").strip()
        sel_lower = sel.lower()
        opts = []
        valid_lower = {"default", *enabled_names}
        if include_current_if_unlisted and sel_lower not in valid_lower:
            if sel_lower in agents and not agents[sel_lower].get("enabled", True):
                note = "current — disabled"
            elif sel_lower in schedules.LEGACY_ALIASES:
                note = "current — legacy"
            elif ":" in sel:
                note = "current — direct"
            else:
                note = "current — missing"
            opts.append(f'<option value="{html.escape(sel)}" selected>{html.escape(sel)} ({note})</option>')
        default_text = f"Default (timer role → {timer_default})" if timer_default else "Default (timer role)"
        opts.append(
            f'<option value="default"{" selected" if sel_lower == "default" else ""}>'
            f'{html.escape(default_text)}</option>'
        )
        for name in enabled_names:
            opts.append(
                f'<option value="{html.escape(name)}"{" selected" if sel_lower == name else ""}>'
                f'{html.escape(name)} ({html.escape(agents[name]["engine"])}:{html.escape(model_label(agents[name]))})</option>'
            )
        return "".join(opts)

    # Scheduled jobs summary badges
    health_badges = []
    if sched_summary["total"] == 0:
        health_badges.append('<span class="badge badge-kind">none active</span>')
    else:
        if sched_summary["healthy"]:
            health_badges.append(f'<span class="badge badge-on">{sched_summary["healthy"]} healthy</span>')
        if sched_summary["warn"]:
            health_badges.append(f'<span class="badge badge-warn">{sched_summary["warn"]} warning</span>')
        if sched_summary["unhealthy"]:
            health_badges.append(f'<span class="badge badge-err">{sched_summary["unhealthy"]} unhealthy</span>')

    # Mass replace toolbar
    bulk_bar = ""
    if sched_summary["editable"] > 0 and enabled_names:
        from_opts = [
            f'<option value="{html.escape(s["value"])}">'
            f'{html.escape(s["value"])} ({s["count"]} job{"s" if s["count"] != 1 else ""})</option>'
            for s in sched_sources
        ]
        from_opts.append(
            f'<option value="*">All active jobs ({sched_summary["editable"]} '
            f'job{"s" if sched_summary["editable"] != 1 else ""})</option>'
        )
        bulk_target_default = timer_default if timer_default in enabled_names else enabled_names[0]
        bulk_bar = f"""
    <form method="post" class="bulk-bar" onsubmit="return confirmBulkReplace(this)">
      <input type="hidden" name="token" value="{FORM_TOKEN}">
      <input type="hidden" name="action" value="replace_schedules">
      <span class="muted" style="font-weight:600;">Replace</span>
      <select name="from_agent" aria-label="Source agent">{"".join(from_opts)}</select>
      <span class="muted">→</span>
      <select name="to_agent" aria-label="Target agent">{target_options(bulk_target_default)}</select>
      <button type="submit">Replace All</button>
    </form>"""

    # Individual scheduled job cards
    sched_cards = []
    health_meta = {
        "healthy": ("badge-on", "Healthy", ""),
        "warn": ("badge-warn", "Warning", " job-card-warn"),
        "unhealthy": ("badge-err", "Unhealthy", " job-card-err"),
    }
    for item in sched_items:
        h_cls, h_txt, card_cls = health_meta[item["health"]]
        if item["kind"] == "system":
            kind_html = f'<span class="badge badge-kind">system</span><code>{html.escape(item["cron"])}</code>'
        elif item["kind"] == "schedule":
            kind_html = f'<span class="badge badge-eng">schedule</span><code>{html.escape(item["cron"])}</code>'
        else:
            kind_html = '<span class="badge badge-kind">follow-up</span>'

        due_html = f'<span class="muted">Next: {html.escape(item["due_local"])}</span>'
        if item["overdue"]:
            due_html += ' <span class="badge badge-warn">overdue</span>'

        if item["editable"] and enabled_names:
            assign_html = f"""
            <form method="post" class="job-assign">
              <input type="hidden" name="token" value="{FORM_TOKEN}">
              <input type="hidden" name="action" value="update_schedule">
              <input type="hidden" name="timer_id" value="{item['id']}">
              <select name="to_agent" aria-label="Agent for job #{item['id']}">{target_options(item["configured"] or "default", include_current_if_unlisted=True)}</select>
              <button class="btn-sm">Update</button>
            </form>"""
        elif item["kind"] == "system":
            assign_html = f'<span class="muted">Uses <b>{html.escape(item["role"])}</b> default above</span>'
        else:
            assign_html = '<span class="muted">No enabled agents</span>'

        prompt_text = item["prompt"]
        if len(prompt_text) > 180:
            prompt_html = (
                f'<details class="job-prompt"><summary>{html.escape(prompt_text[:180])}… '
                f'<span class="muted">(show full)</span></summary>'
                f'<div style="margin-top:.35rem;">{html.escape(prompt_text)}</div></details>'
            )
        else:
            prompt_html = f'<div class="job-prompt">{html.escape(prompt_text)}</div>'

        configured_display = f"role:{item['role']}" if item["kind"] == "system" else (item["configured"] or "default")
        meta_lines = [
            f'<div class="meta"><b>Configured:</b> <code>{html.escape(configured_display)}</code> '
            f'→ <b>Resolves to:</b> {html.escape(item["resolved_label"])}</div>'
        ]

        lr = item["last_run"]
        if lr:
            lr_status = lr["status"]
            lr_extra = ""
            if lr_status == "failed":
                if item["last_run_stale"]:
                    lr_extra = f' on previous agent <code>{html.escape(lr["model"] or "default")}</code> (reassigned; awaiting next run)'
                elif lr["error"]:
                    lr_extra = f' — {html.escape(lr["error"][:160])}'
            lr_cls = "meta-err" if (lr_status == "failed" and not item["last_run_stale"]) else ""
            meta_lines.append(
                f'<div class="meta {lr_cls}"><b>Last run:</b> {html.escape(lr_status)} · '
                f'{html.escape(lr["created_local"])}{lr_extra}</div>'
            )
        else:
            meta_lines.append('<div class="meta"><b>Last run:</b> never</div>')

        issues_html = ""
        if item["issues"]:
            list_cls = "issue-list issue-list-warn" if item["health"] == "warn" else "issue-list"
            li = "".join(f"<li>{html.escape(msg)}</li>" for msg in item["issues"])
            issues_html = f'<ul class="{list_cls}">{li}</ul>'

        sched_cards.append(f"""
        <div class="job-card{card_cls}">
          <div class="agent-head">
            <div class="agent-title">
              <strong>#{item['id']}</strong>
              {kind_html}
              <span class="badge {h_cls}">{h_txt}</span>
              {due_html}
            </div>
            {assign_html}
          </div>
          {prompt_html}
          {"".join(meta_lines)}
          {issues_html}
        </div>""")

    # Role defaults rows
    role_rows = []
    for role in registry.ROLES:
        current = defaults.get(role, "")
        options = "".join(
            f'<option value="{html.escape(name)}"{" selected" if name == current else ""}>'
            f'{html.escape(name)} ({html.escape(agents[name]["engine"])}:{html.escape(model_label(agents[name]))})</option>'
            for name in agent_names
        )
        role_rows.append(
            f'<div class="role-row">'
            f'<div><div class="role-name">{html.escape(role)}</div>'
            f'<div class="muted">{html.escape(ROLE_DESCRIPTIONS[role])}</div></div>'
            f'<select name="default_{html.escape(role)}">{options}</select>'
            f'</div>'
        )

    # Configured agents cards
    cards = []
    for name in agent_names:
        cfg = agents[name]
        enabled = cfg.get("enabled", True)
        status_cls = "badge-on" if enabled else "badge-off"
        status_txt = "enabled" if enabled else "disabled"
        extra_str = " ".join(cfg.get("extra_args") or [])
        payload = html.escape(json.dumps({
            "name": name,
            "engine": cfg["engine"],
            "model": cfg["model"],
            "description": cfg.get("description", ""),
            "system_prompt": cfg.get("system_prompt", ""),
            "extra_args": extra_str,
            "enabled": enabled,
        }), quote=True)
        cards.append(f"""
        <div class="agent-card{' disabled-card' if not enabled else ''}">
          <div class="agent-head">
            <div class="agent-title">
              <strong>{html.escape(name)}</strong>
              <span class="badge badge-eng">{html.escape(cfg['engine'])}</span>
              <code class="model-tag">{html.escape(model_label(cfg))}</code>
              <span class="badge {status_cls}">{status_txt}</span>
            </div>
            <div class="actions">
              <button type="button" class="btn-sm" onclick="testAgent('{html.escape(name)}', this)">Test</button>
              <button type="button" class="btn-sm" onclick='editAgent({payload})'>Edit</button>
              <form method="post" style="display:inline">
                <input type="hidden" name="token" value="{FORM_TOKEN}">
                <input type="hidden" name="action" value="toggle">
                <input type="hidden" name="name" value="{html.escape(name)}">
                <button class="btn-sm">{'Disable' if enabled else 'Enable'}</button>
              </form>
              <form method="post" style="display:inline" onsubmit="return confirm('Delete agent {html.escape(name)}?')">
                <input type="hidden" name="token" value="{FORM_TOKEN}">
                <input type="hidden" name="action" value="delete">
                <input type="hidden" name="name" value="{html.escape(name)}">
                <button class="btn-sm btn-danger">Delete</button>
              </form>
            </div>
          </div>
          {f'<p class="desc">{html.escape(cfg["description"])}</p>' if cfg.get("description") else ''}
          {f'<div class="meta"><b>System prompt:</b> {html.escape(cfg["system_prompt"][:200])}{"…" if len(cfg["system_prompt"]) > 200 else ""}</div>' if cfg.get("system_prompt") else ''}
          {f'<div class="meta"><b>Extra args:</b> <code>{html.escape(extra_str)}</code></div>' if extra_str else ''}
          <div class="test-out" id="test-{html.escape(name)}"></div>
        </div>""")

    engine_options = "".join(
        f'<option value="{html.escape(eng)}">{html.escape(eng)}</option>'
        for eng in sorted(ENGINES)
    )
    model_options = json.dumps(engines).replace("<", r"\u003c")
    banner = ""
    if error:
        banner = f'<div class="banner banner-err">{html.escape(error)}</div>'
    elif flash:
        banner = f'<div class="banner banner-ok">{html.escape(flash)}</div>'

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NeuralAgent Admin</title>
<style>
  :root {{
    --bg: #0f1115; --card: #171a21; --border: #262b36; --text: #e6e9ef;
    --muted: #8b93a7; --accent: #5b8cff; --ok: #34d399; --warn: #f59e0b; --err: #f87171;
  }}
  @media (prefers-color-scheme: light) {{
    :root {{
      --bg: #f6f7f9; --card: #ffffff; --border: #e2e6ee; --text: #14171f;
      --muted: #5c6578; --accent: #2563eb; --ok: #059669; --warn: #d97706; --err: #dc2626;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{ font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
          background: var(--bg); color: var(--text); max-width: 900px; margin: 2rem auto; padding: 0 1.25rem; }}
  h1 {{ font-size: 1.6rem; margin: 0 0 .25rem; }}
  h2 {{ font-size: 1.15rem; margin: 0 0 1rem; }}
  .subtitle {{ color: var(--muted); margin: 0 0 1.5rem; font-size: .92rem; }}
  .panel {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px;
            padding: 1.25rem; margin-bottom: 1.25rem; }}
  .banner {{ padding: .7rem 1rem; border-radius: 8px; margin-bottom: 1rem; font-size: .92rem; }}
  .banner-ok {{ background: rgba(52, 211, 153, .14); border: 1px solid var(--ok); }}
  .banner-err {{ background: rgba(248, 113, 113, .14); border: 1px solid var(--err); }}
  .role-row {{ display: flex; justify-content: space-between; align-items: center; gap: 1rem;
               padding: .6rem 0; border-bottom: 1px solid var(--border); }}
  .role-row:last-of-type {{ border-bottom: none; }}
  .role-name {{ font-weight: 600; text-transform: capitalize; }}
  .muted {{ color: var(--muted); font-size: .84rem; }}
  select, input[type=text], textarea {{
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: .48rem .65rem; font: inherit; }}
  select {{ min-width: 260px; }}
  .agent-card {{ border: 1px solid var(--border); border-radius: 8px; padding: .9rem 1rem;
                 margin-bottom: .75rem; background: var(--bg); }}
  .disabled-card {{ opacity: .6; }}
  .agent-head {{ display: flex; justify-content: space-between; align-items: center; gap: .75rem; flex-wrap: wrap; }}
  .agent-title {{ display: flex; align-items: center; gap: .5rem; flex-wrap: wrap; }}
  .badge {{ font-size: .75rem; padding: .15rem .45rem; border-radius: 999px; font-weight: 600; }}
  .badge-eng {{ background: rgba(91, 140, 255, .18); color: var(--accent); }}
  .badge-on {{ background: rgba(52, 211, 153, .16); color: var(--ok); }}
  .badge-warn {{ background: rgba(245, 158, 11, .16); color: var(--warn); }}
  .badge-err {{ background: rgba(248, 113, 113, .16); color: var(--err); }}
  .badge-off, .badge-kind {{ background: rgba(139, 147, 167, .2); color: var(--muted); }}
  .panel-head {{ display: flex; justify-content: space-between; align-items: center; gap: .75rem; flex-wrap: wrap; margin-bottom: 1rem; }}
  .panel-head h2 {{ margin: 0; }}
  .bulk-bar {{ display: flex; align-items: center; gap: .5rem; flex-wrap: wrap; padding: .75rem .9rem;
               margin-bottom: .9rem; border: 1px solid var(--border); border-radius: 8px; background: var(--bg); }}
  .bulk-bar select {{ min-width: 190px; }}
  .job-card {{ border: 1px solid var(--border); border-radius: 8px; padding: .85rem 1rem;
               margin-bottom: .65rem; background: var(--bg); }}
  .job-card-err {{ border-color: rgba(248, 113, 113, .45); }}
  .job-card-warn {{ border-color: rgba(245, 158, 11, .45); }}
  .job-prompt {{ margin: .45rem 0 .25rem; font-size: .92rem; white-space: pre-wrap; word-break: break-word; }}
  .job-prompt summary {{ cursor: pointer; }}
  .job-assign {{ display: flex; align-items: center; gap: .4rem; flex-wrap: wrap; }}
  .job-assign select {{ min-width: 210px; font-size: .85rem; padding: .32rem .55rem; }}
  .meta-err {{ color: var(--err); }}
  .issue-list {{ margin: .35rem 0 0; padding-left: 1.15rem; font-size: .83rem; color: var(--err); }}
  .issue-list-warn {{ color: var(--warn); }}
  .model-tag {{ font-size: .85rem; color: var(--muted); }}
  .desc {{ margin: .5rem 0 .25rem; font-size: .92rem; }}
  .meta {{ font-size: .83rem; color: var(--muted); margin-top: .25rem; }}
  .actions {{ display: flex; gap: .4rem; flex-wrap: wrap; }}
  button {{ background: var(--accent); color: #fff; border: none; border-radius: 6px;
            padding: .5rem .9rem; font: inherit; font-weight: 500; cursor: pointer; }}
  .btn-sm {{ padding: .3rem .6rem; font-size: .82rem; background: var(--card);
             color: var(--text); border: 1px solid var(--border); }}
  .btn-danger {{ color: var(--err); }}
  .grid {{ display: grid; grid-template-columns: 1fr 1fr 1fr; gap: .75rem; }}
  @media (max-width: 680px) {{ .grid {{ grid-template-columns: 1fr; }} }}
  label {{ display: block; font-size: .84rem; color: var(--muted); margin-bottom: .25rem; }}
  .field {{ margin-bottom: .8rem; }}
  .field input[type=text], .field select, .field textarea {{ width: 100%; }}
  .test-out {{ margin-top: .5rem; font-size: .84rem; font-family: ui-monospace, monospace; color: var(--muted); }}
</style>
</head>
<body>
  <h1>NeuralAgent Admin</h1>
  <p class="subtitle">Configure named agents across engines ({", ".join(sorted(ENGINES))}) and assign default agents per role. Changes apply immediately.</p>
  {banner}

  <section class="panel">
    <h2>Default Agents by Role</h2>
    <form method="post">
      <input type="hidden" name="token" value="{FORM_TOKEN}">
      <input type="hidden" name="action" value="defaults">
      {"".join(role_rows)}
      <div style="margin-top: 1rem;"><button>Save Defaults</button></div>
    </form>
  </section>

  <section class="panel" id="schedules">
    <div class="panel-head">
      <h2>Scheduled Jobs ({sched_summary["total"]})</h2>
      <div class="agent-title">{"".join(health_badges)}</div>
    </div>
    {bulk_bar}
    {"".join(sched_cards) or '<p class="muted">No active scheduled jobs or follow-ups.</p>'}
  </section>

  <section class="panel">
    <h2>Configured Agents ({len(agents)})</h2>
    {"".join(cards) or '<p class="muted">No agents configured yet.</p>'}
  </section>

  <section class="panel" id="editor">
    <h2 id="form-title">Add / Edit Agent</h2>
    <form method="post">
      <input type="hidden" name="token" value="{FORM_TOKEN}">
      <input type="hidden" name="action" value="upsert">
      <div class="grid">
        <div class="field">
          <label for="f-name">Agent Name</label>
          <input type="text" id="f-name" name="name" placeholder="e.g. researcher" required pattern="[a-z0-9][a-z0-9_-]*">
        </div>
        <div class="field">
          <label for="f-engine">Engine</label>
          <select id="f-engine" name="engine">{engine_options}</select>
        </div>
        <div class="field">
          <label for="model-choice">Model</label>
          <select id="model-choice" name="model" required></select>
          <input type="text" id="f-model" name="model" aria-label="Custom model ID" placeholder="Custom model ID" required disabled hidden>
          <small class="muted" id="catalog-note"></small>
        </div>
      </div>
      <div class="field">
        <label for="f-desc">Description (shown to other agents via list_agents)</label>
        <input type="text" id="f-desc" name="description" placeholder="What this agent specializes in">
      </div>
      <div class="field">
        <label for="f-sys">Extra System Prompt (optional)</label>
        <textarea id="f-sys" name="system_prompt" rows="3" placeholder="Optional persona or instructions for this agent"></textarea>
      </div>
      <div class="field">
        <label for="f-args">Extra CLI Arguments (optional, shell-quoted)</label>
        <input type="text" id="f-args" name="extra_args" placeholder="e.g. --effort high">
      </div>
      <div class="field">
        <label><input type="checkbox" id="f-enabled" name="enabled" value="1" checked> Enabled</label>
      </div>
      <button>Save Agent</button>
      <button type="button" class="btn-sm" onclick="resetForm()" style="margin-left:.5rem;">Clear</button>
    </form>
  </section>

<script>
const FORM_TOKEN = {json.dumps(FORM_TOKEN)};
const BASE = location.pathname.startsWith("/admin") ? "/admin" : "";
const catalogs = {model_options};
const engineField = document.getElementById("f-engine");
const choice = document.getElementById("model-choice");
const custom = document.getElementById("f-model");
function showModels(saved = "") {{
  const info = catalogs[engineField.value];
  const ids = info.models;
  const labels = info.labels || {{}};
  choice.replaceChildren(new Option("Default (" + info.default_model + ")", "default"));
  for (const id of ids) choice.add(new Option(labels[id] || id, id));
  choice.add(new Option("Custom model…", ""));
  const manual = saved && saved !== "default" && !ids.includes(saved);
  custom.value = manual ? saved : "";
  choice.value = manual ? "" : saved || "default";
  document.getElementById("catalog-note").textContent = !ids.length
    ? "Catalog unavailable. Enter a model ID or reload to retry."
    : engineField.value === "codex" && !ids.includes(info.default_model)
      ? "Default is absent from the current catalog. Choose a listed model." : "";
  choice.onchange();
}}
choice.onchange = () => {{
  const manual = choice.value === "";
  choice.required = !manual;
  choice.name = manual ? "" : "model";
  custom.hidden = custom.disabled = !manual;
}};
engineField.onchange = () => showModels();
showModels();
setInterval(async () => {{
  if (document.hidden) return;
  try {{
    const response = await fetch(BASE + "/api/engines", {{cache: "no-store"}});
    if (!response.ok) return;
    const next = (await response.json()).codex;
    if (!next.models.length || JSON.stringify(next) === JSON.stringify(catalogs.codex)) return;
    catalogs.codex = next;
    if (engineField.value === "codex" && choice.value) showModels(choice.value);
  }} catch {{ /* Keep the current choices until the next refresh. */ }}
}}, 300000);
function confirmBulkReplace(form) {{
  const fromOpt = form.from_agent.options[form.from_agent.selectedIndex].text;
  const toOpt = form.to_agent.options[form.to_agent.selectedIndex].text;
  return confirm(`Move scheduled jobs from "${{fromOpt}}" to "${{toOpt}}"?`);
}}
function editAgent(a) {{
  document.getElementById("form-title").textContent = "Edit Agent: " + a.name;
  document.getElementById("f-name").value = a.name;
  document.getElementById("f-engine").value = a.engine;
  showModels(a.model);
  document.getElementById("f-desc").value = a.description || "";
  document.getElementById("f-sys").value = a.system_prompt || "";
  document.getElementById("f-args").value = a.extra_args || "";
  document.getElementById("f-enabled").checked = !!a.enabled;
  document.getElementById("editor").scrollIntoView({{behavior: "smooth"}});
}}
function resetForm() {{
  document.getElementById("form-title").textContent = "Add / Edit Agent";
  for (const id of ["f-name", "f-model", "f-desc", "f-sys", "f-args"]) document.getElementById(id).value = "";
  showModels();
  document.getElementById("f-enabled").checked = true;
}}
async function testAgent(name, btn) {{
  const out = document.getElementById("test-" + name);
  btn.disabled = true;
  out.textContent = "Testing " + name + "...";
  try {{
    const res = await fetch(BASE + "/api/test", {{
      method: "POST",
      headers: {{"Content-Type": "application/json"}},
      body: JSON.stringify({{token: FORM_TOKEN, name}})
    }});
    const data = await res.json();
    out.textContent = data.ok
      ? `✓ ${{data.engine}}:${{data.model}} replied "${{data.reply}}" in ${{data.seconds}}s`
      : `✗ ${{data.error}}`;
  }} catch (e) {{
    out.textContent = "✗ " + e;
  }} finally {{
    btn.disabled = false;
  }}
}}
</script>
</body>
</html>"""


class Admin(http.server.BaseHTTPRequestHandler):
    def _route(self) -> tuple[str, dict]:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/admin" or path.startswith("/admin/"):
            path = path[len("/admin"):] or "/"
        return path, urllib.parse.parse_qs(parsed.query)

    def do_GET(self):
        path, qs = self._route()
        if path == "/api/agents":
            return self.reply_json(registry.load_registry())
        if path == "/api/engines":
            return self.reply_json(agent_sdk.runner_engines())
        if path == "/api/status":
            return self.reply_json(agent_sdk.get_status())
        if path == "/api/schedules":
            return self.reply_json(schedules.list_schedules())
        self.reply_html(render_page(flash=qs.get("msg", [""])[0], error=qs.get("err", [""])[0]))

    def do_POST(self):
        path, _ = self._route()
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode()
        if path == "/api/test":
            body = json.loads(raw or "{}")
            if body.get("token") != FORM_TOKEN:
                return self.reply_json({"ok": False, "error": "Form token expired; reload page."}, 403)
            name = body.get("name", "")
            started = time.monotonic()
            try:
                res = run_agent("Reply with just the word OK.", agent_name=name, harness=False)
                return self.reply_json({
                    "ok": True,
                    "engine": res["engine"],
                    "model": res["model"],
                    "reply": res["text"][:120],
                    "seconds": round(time.monotonic() - started, 1),
                })
            except Exception as exc:
                return self.reply_json({"ok": False, "error": str(exc)}, 500)

        form = urllib.parse.parse_qs(raw, keep_blank_values=True)
        one = lambda k: form.get(k, [""])[0]
        if one("token") != FORM_TOKEN:
            return self.reply_html("This form is out of date. Reload the page.", 403)

        action = one("action")
        try:
            if action == "defaults":
                updates = {r: one(f"default_{r}") for r in registry.ROLES if one(f"default_{r}")}
                registry.set_defaults(updates)
                return self.redirect(msg="Saved default agents.")
            if action == "upsert":
                extra = shlex.split(one("extra_args")) if one("extra_args").strip() else []
                registry.upsert_agent(
                    one("name"),
                    engine=one("engine"),
                    model=one("model"),
                    description=one("description"),
                    system_prompt=one("system_prompt"),
                    extra_args=extra,
                    enabled=one("enabled") == "1",
                )
                return self.redirect(msg=f"Saved agent '{one('name').strip().lower()}'.")
            if action == "update_schedule":
                try:
                    timer_id = int(one("timer_id"))
                except ValueError:
                    raise ValueError("Invalid scheduled job ID.")
                to_agent = one("to_agent").strip().lower()
                schedules.update_schedule_agent(timer_id, to_agent)
                return self.redirect(msg=f"Updated scheduled job #{timer_id} to '{to_agent}'.")
            if action == "replace_schedules":
                from_agent = one("from_agent").strip()
                to_agent = one("to_agent").strip().lower()
                count = schedules.replace_schedule_agents(from_agent, to_agent)
                src_label = "all active jobs" if from_agent == "*" else f"'{from_agent}'"
                if count:
                    return self.redirect(
                        msg=f"Moved {count} scheduled job{'s' if count != 1 else ''} from {src_label} to '{to_agent}'."
                    )
                return self.redirect(msg=f"No scheduled jobs needed moving from {src_label} to '{to_agent}'.")
            if action == "toggle":
                name = one("name")
                cfg = registry.get_agent(name)
                if cfg:
                    new_enabled = not cfg.get("enabled", True)
                    registry.upsert_agent(name, **{**cfg, "enabled": new_enabled})
                    msg = f"{'Enabled' if new_enabled else 'Disabled'} agent '{name}'."
                    if not new_enabled:
                        used = schedules.count_schedules_using(name)
                        if used:
                            verb = "references" if used == 1 else "reference"
                            msg += f" {used} scheduled job{'s' if used != 1 else ''} still {verb} '{name}' — reassign below."
                    return self.redirect(msg=msg)
            if action == "delete":
                name = one("name")
                registry.delete_agent(name)
                msg = f"Deleted agent '{name}'."
                used = schedules.count_schedules_using(name)
                if used:
                    verb = "references" if used == 1 else "reference"
                    msg += f" {used} scheduled job{'s' if used != 1 else ''} still {verb} '{name}' — reassign below."
                return self.redirect(msg=msg)
        except ValueError as exc:
            return self.redirect(err=str(exc))
        return self.redirect()

    def redirect(self, msg: str = "", err: str = ""):
        qs = urllib.parse.urlencode({k: v for k, v in [("msg", msg), ("err", err)] if v})
        ref = urllib.parse.urlparse(self.headers.get("Referer", "")).path
        base = "/admin" if (ref.startswith("/admin") or self.path.startswith("/admin")) else "/"
        self.send_response(303)
        self.send_header("Location", f"{base}?{qs}" if qs else base)
        self.end_headers()

    def reply_html(self, body: str, status: int = 200):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def reply_json(self, payload: dict, status: int = 200):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    registry.load_registry()  # seed data/agents.json on first boot
    print(f"admin: serving on http://{HOST}:{PORT}")
    http.server.ThreadingHTTPServer((HOST, PORT), Admin).serve_forever()

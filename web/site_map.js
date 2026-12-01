// The sitemap sites.py adds to every page: a "Sites" button (or ⌘K / Ctrl+K)
// opens a search over every site, by title, keywords, folder, headings,
// comments and text, or browse them folder by folder. Sites come from
// /_sites.json, which reads each site's <meta name="keywords"> and
// <meta name="folder">. On / it's the whole page instead of an overlay.
(() => {
  const PAGE = !!document.currentScript?.hasAttribute("data-page");
  const css = `
  #sm{--bg:#fff;--fg:#16181d;--muted:#6b7280;--line:#e5e7eb;--hl:#eef2ff;--accent:#4f46e5;
      font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;color:var(--fg)}
  @media (prefers-color-scheme:dark){#sm{--bg:#17181c;--fg:#e8e9ed;--muted:#9ca3af;--line:#2c2e35;--hl:#25263a;--accent:#818cf8}}
  #sm *{box-sizing:border-box}
  #sm-btn{position:fixed;left:18px;bottom:18px;z-index:2147483000;border:1px solid var(--line);border-radius:999px;
      padding:10px 14px;background:var(--bg);color:var(--fg);font:600 13px inherit;font-family:inherit;
      box-shadow:0 4px 14px rgba(0,0,0,.18);cursor:pointer}
  #sm-back{position:fixed;inset:0;z-index:2147483002;background:rgba(0,0,0,.35);display:none}
  #sm.open #sm-back{display:block}
  #sm-box{margin:8vh auto 0;width:min(640px,calc(100vw - 24px));max-height:80vh;display:flex;flex-direction:column;
      background:var(--bg);border:1px solid var(--line);border-radius:16px;box-shadow:0 18px 50px rgba(0,0,0,.3);overflow:hidden}
  #sm.page #sm-back{display:block;position:static;background:var(--bg);min-height:100vh}
  #sm.page #sm-box{margin:0 auto;max-height:none;border:0;box-shadow:none;border-radius:0}
  #sm.page #sm-btn{display:none}
  @media (max-width:520px){#sm-box{margin:0;width:100vw;max-height:100vh;height:100vh;border-radius:0;border:0}}
  #sm-top{display:flex;gap:8px;padding:12px;border-bottom:1px solid var(--line)}
  #sm-q{flex:1;font:inherit;font-size:16px;padding:9px 12px;border:1px solid var(--line);border-radius:10px;
      background:var(--bg);color:var(--fg);outline:none}
  #sm-q:focus{border-color:var(--accent)}
  #sm-x{border:0;background:transparent;color:var(--fg);font-size:20px;cursor:pointer}
  #sm.page #sm-x{display:none}
  #sm-list{overflow-y:auto;padding:6px 0 12px}
  .sm-folder{padding:12px 16px 4px;font-size:12px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;color:var(--muted)}
  .sm-item{display:block;padding:9px 16px;color:inherit;text-decoration:none;border-left:3px solid transparent}
  .sm-item:hover,.sm-item.sel{background:var(--hl);border-left-color:var(--accent)}
  .sm-t{font-weight:620} .sm-d{color:var(--muted);font-size:13px}
  .sm-m{font-size:12px;color:var(--muted);margin-top:3px;display:flex;flex-wrap:wrap;gap:4px}
  .sm-tag{border:1px solid var(--line);border-radius:999px;padding:0 7px;cursor:pointer}
  .sm-hit{font-size:12.5px;color:var(--accent);margin-top:2px}
  .sm-empty{padding:30px;text-align:center;color:var(--muted)}`;

  const root = document.createElement("div");
  root.id = "sm";
  root.innerHTML = `<style>${css}</style><button id="sm-btn" title="All sites (⌘K)">🗂 Sites</button>
    <div id="sm-back"><div id="sm-box"><div id="sm-top">
      <input id="sm-q" placeholder="Search sites: title, keyword, folder, section…" autocomplete="off">
      <button id="sm-x" title="Close">×</button></div><div id="sm-list"></div></div></div>`;
  document.body.appendChild(root);
  const $ = (id) => root.querySelector("#" + id);
  const q = $("sm-q"), list = $("sm-list");
  let sites = null, shown = [], sel = 0;
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

  async function load() {
    try { sites = await (await fetch("/_sites.json")).json(); } catch { sites = []; }
    render();
  }

  // Every word must match somewhere; where it matches decides the order.
  function score(site, words) {
    const fields = [[site.title, 10], [site.keywords.join(" "), 8], [site.folder, 6], [site.name, 5],
                    [site.headings.map((h) => h.text).join(" "), 4], [site.description, 3],
                    [site.comments.join(" "), 2], [site.text, 1]];
    let total = 0, hit = null;
    for (const w of words) {
      let best = 0;
      for (const [text, weight] of fields) if (text.toLowerCase().includes(w)) best = Math.max(best, weight);
      if (!best) return [0, null];
      total += best;
      hit = hit || site.headings.find((h) => h.text.toLowerCase().includes(w)) || null;
    }
    return [total, hit];
  }

  function render() {
    if (!sites) { list.innerHTML = `<div class="sm-empty">Loading…</div>`; return; }
    const words = q.value.toLowerCase().split(/\s+/).filter(Boolean);
    let html = "";
    if (words.length) {
      shown = sites.map((s) => [s, ...score(s, words)]).filter((x) => x[1]).sort((a, b) => b[1] - a[1]);
      html = shown.map(([s, , hit], i) => item(s, hit, i, true)).join("");
    } else {  // browse: folders A–Z (unfiled last), newest first inside each
      const groups = {};
      for (const s of sites) (groups[s.folder] ||= []).push(s);
      const names = Object.keys(groups).sort((a, b) => (!a) - (!b) || a.localeCompare(b));
      shown = [];
      for (const f of names) {
        html += `<div class="sm-folder">${esc(f || "Unfiled")}</div>`;
        for (const s of groups[f].sort((a, b) => b.updated - a.updated)) { html += item(s, null, shown.length, false); shown.push([s]); }
      }
    }
    sel = Math.min(sel, Math.max(shown.length - 1, 0));
    list.innerHTML = html || `<div class="sm-empty">${sites.length ? "No site matches." : "No sites yet."}</div>`;
    mark();
  }

  function item(s, hit, i, showFolder) {
    const tags = [showFolder && s.folder ? `<span class="sm-tag" data-q="${esc(s.folder)}">🗂 ${esc(s.folder)}</span>` : "",
                  ...s.keywords.map((k) => `<span class="sm-tag" data-q="${esc(k)}">${esc(k)}</span>`)].join("");
    const href = s.url + (!hit ? "" : hit.id ? "#" + hit.id : "#:~:text=" + encodeURIComponent(hit.text));
    return `<a class="sm-item" data-i="${i}" href="${esc(href)}"><div class="sm-t">${esc(s.title)}</div>
      ${s.description ? `<div class="sm-d">${esc(s.description)}</div>` : ""}
      ${hit ? `<div class="sm-hit">§ ${esc(hit.text)}</div>` : ""}
      ${tags ? `<div class="sm-m">${tags}</div>` : ""}</a>`;
  }

  function mark() {
    list.querySelectorAll(".sm-item").forEach((a) => a.classList.toggle("sel", +a.dataset.i === sel));
    list.querySelector(".sm-item.sel")?.scrollIntoView({block: "nearest"});
  }

  function setOpen(open) {
    root.classList.toggle("open", open);
    if (open) { q.focus(); q.select(); if (!sites) load(); }
  }

  list.onclick = (e) => {  // a tag searches for itself instead of opening the site
    const tag = e.target.closest(".sm-tag");
    if (tag) { e.preventDefault(); q.value = tag.dataset.q; sel = 0; render(); q.focus(); }
  };
  q.oninput = () => { sel = 0; render(); };
  q.onkeydown = (e) => {
    if (e.key === "ArrowDown") { sel = Math.min(sel + 1, shown.length - 1); mark(); e.preventDefault(); }
    if (e.key === "ArrowUp") { sel = Math.max(sel - 1, 0); mark(); e.preventDefault(); }
    if (e.key === "Enter") list.querySelector(".sm-item.sel")?.click();
    if (e.key === "Escape" && !PAGE) setOpen(false);
  };
  $("sm-btn").onclick = () => setOpen(true);
  $("sm-x").onclick = () => setOpen(false);
  $("sm-back").onclick = (e) => { if (e.target.id === "sm-back" && !PAGE) setOpen(false); };
  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); setOpen(true); }
  });
  if (PAGE) { root.classList.add("page"); setOpen(true); }
})();

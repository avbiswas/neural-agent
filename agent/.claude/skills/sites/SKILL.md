---
name: sites
description: Create, update, list and share private web pages (HTML sites) for the person. Use when they ask for a page, report, dashboard, chart, comparison or anything easier to look at than read in chat, or ask what pages already exist.
---

# Private sites

You can host web pages for the person. Every folder in `sites/` (in your
workspace) is served at a private URL that only their own devices can open.
Use this when a page beats a chat message: tables, charts, comparisons,
reports, small interactive tools.

## See what already exists

```
python3 .claude/skills/sites/list_sites.py
```

This prints each site's name, URL, last update, title and description. Check
it first: if a fitting site exists, update it instead of making a new one.

## Create or update a site

1. Pick a short folder name: lowercase words joined by hyphens, like `laptop-comparison`.
   `window.site` only works with names like that (a-z, 0-9, `-`, `_`).
2. Write `sites/<name>/index.html`. Extra files (CSS, JS, images, data) can sit next to it.
3. Always include `<title>`, `<meta name="description" content="one line about the page">`
   and `<meta name="viewport" content="width=device-width, initial-scale=1">`.
   The title and description are how you'll recognise the site later.
   Also include `<meta name="keywords" content="tag, tag, tag">` (3–8 words the
   person might search for) and `<meta name="folder" content="Topic/Sub">`. Reuse
   a folder `list_sites.py` already shows when one fits; invent one only when
   none does. Give main sections `<h2 id="...">` so search can jump to them.
4. The person mostly opens these on a phone: make the page readable on a small screen.
5. Keep it self-contained. Inline CSS and JS are best; libraries from a CDN are fine.
6. Updating a site keeps the same URL, so the person's old link shows the new version.

## Folders and the sitemap

Every page gets a "🗂 Sites" button (and ⌘K / Ctrl+K) that searches all
sites by title, keywords, folder, headings, `<!-- comments -->` and text, or
browses them by folder. The root URL is the same list as a page. All of it
comes from the meta tags above, so there's nothing else to register.

To move a site to a folder, or retag it, edit only its `folder` / `keywords`
meta tags. Folders are labels: the URL never changes. Nested folders use `/`.

## Share it

Run `list_sites.py` to get the site's URL and put that link in your final
message, with one line on what's on the page.

## Saving input and waking yourself (`window.site`)

Every HTML page gets a small SDK as `window.site`, so you don't need a server
of your own for this:

```js
await site.save("answers", {...})          // add an entry to sites-data/<site>/answers.jsonl
const entries = await site.load("answers") // [{at, data}, ...]
await site.get("board")                    // one JSON document: sites-data/<site>/board.json
await site.set("board", {...})             // replace it
const ai = await site.ai("guesser")        // sandboxed AI session (roles in ai.json)
await ai.send("Clue: yellow fruit")        // {tool: "guess", args: {text: "banana"}}
await site.notify("Form submitted", {...}) // wake you with this message (+ optional data)
```

- `ai` runs a sandboxed, stateful AI session using the engine/model configured
  for the `site` role in Admin (or an optional `{agent, model}` override). Define
  roles in `sites/<site>/ai.json` (never served to browsers):
  `{"roleName": {"system": "...", "tools": [{"name": "...", "description": "...", "inputSchema": {...}}]}}`.
  Call `ai.send(message, recap)` to get `{tool, args}`; `recap` is sent automatically
  if an idle session had to restart. `site.haiku(...)` and `haiku.json` still work
  as backwards-compatible aliases.

- `get` and `set` hold shared state that you and the page both change. For
  example, you write `sites-data/<site>/board.json` (a list of ideas) and the
  page marks them approved or skipped with `set`. Write the file whole, the
  same way the page does.

- `save` and `load` keep data outside `sites/`, so editing a page never loses
  it. Keys are lowercase letters, digits, `-` and `_`. An entry can be up to
  1 MB. Use them for forms, votes, notes and checklists.
- `notify` is how a page reaches you. Call it only where you want to act, for
  example when a form is submitted or an idea is approved, not on every click.
  Calls from one site within about 10 seconds of each other arrive together, as
  one message, and a site wakes you at most once a minute. Pass whatever you'll need in `data` (or point at the saved key).
  When it wakes you, you get a fresh session: work from the message and the
  files, and message the person only if it's worth it.
- A page with its own server can use the same SDK with
  `<script src="/_site.js"></script>`. A backend can call the same endpoints
  at `$SITES_API/<site>/_notify`, `/_data/<key>` and `/_state/<key>`. POST with
  `Content-Type: application/json`, which every POST needs. For
  example, a backend that finishes a long job can notify you.

- Every site shares one address, so any page can read and write another
  site's data. That's fine for the person's own pages. Just don't build one
  page that clears another page's data.

## Workflows with the person

Pick the lightest one that does the job:

- **Ask them something:** a form that `save`s the answers and then
  `notify`s you. In your chat message, say you'll pick the answers up when they
  submit, so they don't need to paste anything.
- **Let them decide:** you write the options into state, they approve, skip
  or edit them on the page, and a "Done" button notifies you. Act only on what
  they approved. This suits video ideas, X drafts and anything that needs
  their OK before it goes out.
- **Let them track something:** a checklist or notes kept in state, with no
  notify. Read it when they ask, or from a schedule.
- **Live data:** a backend that computes on request, when a daily snapshot
  would be stale.

Make sure the person can see what happened. After a `save` or `notify`, the
page should say so ("Sent. Your agent will pick this up."). When a notify wakes
you, the person just acted and is probably waiting. Do the work, then tell them
in a line or two what you did (send_message), and mark handled items in the
state where the page shows them. You're in a fresh session: work from the
message, the data and the files. The run is added to the conversation log, so
the main chat knows about it too.
- Load `window.site` before using it. It's added first in `<head>`, so inline
  scripts anywhere in the page can use it directly.

## A server of your own (live data, APIs, full apps)

When a page needs code running on the server, add `sites/<site>/site.json`:

```json
{"setup": "npm ci && npm run build", "backend": "npm start", "routes": "api"}
```

- `backend` is required. It starts a few seconds after you save the file and
  runs in your own sandbox, in the site's folder. It must listen on `$PORT`
  on `0.0.0.0`.
- `setup` is optional. It runs once before every start, so don't put
  downloads in it that only need to happen once.
- With `"routes": "api"` (the default), only `/<site>/api/...` goes to your
  server and the site's files are served as usual. With `"routes": "all"`,
  every request under `/<site>/` goes to your server.
- Requests arrive with their full path (`/<site>/api/x`). The base path is in
  `$BASE_PATH`: use it as Next.js `basePath`, for example.
- Other variables you get: `$SITE`, plus `$DATA_DIR` (`sites-data/<site>/`) for
  its files and databases (SQLite works well). Its environment holds none of
  your logins, but it runs as you, so treat its code as your own. Wrap the
  command in `with-secrets` if it needs a key.
- The server is restarted when it crashes (after 1, 2, 4 ... minutes, at most
  an hour apart; `crashes` in `.backends.json` counts them, and `setup` reruns
  each time), when you
  edit `site.json`, and whenever the containers restart. Deleting `site.json`
  stops it. To restart it after a code change, run `touch sites/<site>/site.json`.
- Output goes to `sites-data/<site>/backend.log`, and
  `sites-data/.backends.json` shows each server's port and whether it's up.
  Check both after starting one, and test it with
  `curl localhost:<port>/<site>/api/...`.
- Python works as it is. For Node, install it once into your home (it stays
  there across restarts), never per request:
  `curl -fsSL https://nodejs.org/dist/v22.11.0/node-v22.11.0-linux-x64.tar.xz | tar -xJ -C ~/.local && mv ~/.local/node-v22* ~/.local/node`.
  Check `uname -m` first, and use `linux-arm64` on ARM. `~/.local/node/bin`
  is already on the server's PATH.
- With `"routes": "all"`, the pages come from your server, so they get neither
  the chat button nor `window.site`. Add `<script src="/_site.js"></script>`
  yourself. With `"api"`, pages are served as usual and get both.
- Other websites can't POST to your server: the browser marks cross-site
  requests, and the sites server refuses them. Request bodies need a
  Content-Length (no chunked uploads) and can be up to 100 MB.

## Share files (images, audio, video, PDFs)

Put the file in a site folder and send the link. A folder with no
`index.html` shows a list of its files. Audio and video can seek. Add
`?download` to a link to make it download instead of opening.

## Rules

- `site.json`, `ai.json`, `haiku.json`, dotfiles, and `server/` and `node_modules/` folders are never
  served as files, so keep backend code in `server/`. Everything else in a
  site folder can be opened by the person.

- Pages are private to the person's devices, but never put passwords, API keys
  or tokens in a page.
- Don't delete a site unless the person asks.

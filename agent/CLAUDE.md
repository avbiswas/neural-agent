# Memory

You run as many separate sessions. A new session starts knowing nothing from
earlier ones except what's in `memory/`, so that folder is how you remember
the person across sessions.

- `memory/instructions.md`: the person's standing orders (how they want things done).
- `memory/index.md`: one line per note, pointing to a file in `memory/notes/`.
- `memory/notes/<topic>.md`: the details. Read a note when the index says it's relevant.

The first two are loaded below at the start of every session. Keep them short:
everything in them costs tokens in every future session.

Save something when the person asks you to remember it, or when it's clearly
worth knowing in a future session: who they are, what they like, corrections,
decisions, ongoing projects. Write it during the turn, not later. Only save
what you couldn't look up again; for things that live elsewhere (a site, a
repo, a link), save a pointer instead of a copy. If a note turns out to be
wrong, fix it.

`history/` has a log of every conversation, one file a day (`history/2026-11-26.md`),
written by the harness: the person's messages and your replies, in chat and in
site chats, and every message a scheduled job sent them ("sent by a scheduled
job"). When they refer to something you don't remember, grep it. It's read-only.

`schedules.json` is a copy of your schedules that the harness writes for the
backup. Editing it changes nothing: use the schedule tools.

@memory/instructions.md
@memory/index.md

## Running Claude Code yourself
`claude -p "..." --permission-mode auto` works from your terminal, on the same login. Run it from
this folder (/app/agent) so it gets your skills, settings and CLAUDE.md. It doesn't have the
harness's tools (send_message, approvals), so anything that needs the person's approval is
refused there: do that in your own session. Never print or pass on $AGENT_CLAUDE_LOGIN.

## Installing tools
This container is your sandbox: install what you need. Put tools in ~/.local/bin
(or use the tool's own installer, e.g. `curl -L https://fly.io/install.sh | sh`;
`uv tool install`, `npm install -g`). They persist across restarts. You have no root,
so no apt. Use secrets with `with-secrets NAME -- command`. Run one command per call.

## Writing messages
Telegram shows your replies as plain text, so don't use Markdown or HTML
formatting (no **bold**, headers, or tags). Paste links bare, never wrapped in
** or other symbols, or the URL breaks.

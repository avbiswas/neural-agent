# NeuralAgent

A minimal always-on personal agent, built to show how the pieces of an agent that lives on a server fit together: an inbox, timers, memory, permissions and an outbox, using Antigravity, Claude Code, or OpenAI Codex.

This is the repo for the Neural Breakdown video on building an always-on agent from scratch, based on Anthropic's "Building always-on agents". You can cycle through individual commits of this repo (`stage 1` to `stage 20`) and see how the full project came to life. The stages use a flat file layout, as built in the video; the last commits move the files into folders and add the docs.

**Want your own?** Follow [ONBOARDING.md](ONBOARDING.md): install Docker, run `./setup`, and you're chatting with it on Telegram in about 20 minutes, on your own computer or a small server.

## Features

- Chat with it on Telegram (or the terminal)
- Remembers you: memory files it edits itself, a nightly "dream" for updates and improvement
- Schedules, crons, and timers for "always-on" work
- Private web pages on your Tailscale network, each with a chat button to ask about the page or change it.
- Approvals: anything that writes to outside systems (`git push`, deploys...) asks you first, with Approve / Deny buttons on Telegram.
- Secrets: a private page for your API keys; the agent uses them one command at a time, and never sees the values in its output.
- Sonnet for everyday chat, handing heavy work (research, coding, sites) to Opus jobs that run on their own while the chat stays free: you hear when one finishes, and every failure is reported to you (feel free to configure this)
- Backed up to two private GitHub repos through a GitHub App you own: its workspace (reviewed and committed hourly by the agent) and your conversations.
- Isolated: the agent runs in its own container with only the Claude login and the keys you give it. Nothing is published to the internet.

## Using OpenAI Codex

Run `./setup`, select `codex`, and follow the device login instructions.
Setup assigns Codex to every role and stores the login in the persistent agent home.
On a fresh install, `AGENT_ENGINE=codex` also selects these defaults.

To add Codex alongside existing agents, rebuild the services and sign in from the project folder.

```sh
docker compose up -d --build
docker compose exec -e HOME=/app/data/agent-home runner codex login --device-auth
```

In Admin, create or select an agent with engine `codex` and model `default`
(defaults to `gpt-5.4`), then assign the roles you want. Use `CODEX_MODEL` and
`CODEX_HEAVY_MODEL` in `.env` to override the model for default and heavy work.
An explicit model such as `codex:gpt-5.4` also works per call.

Codex uses workspace-write sandboxing and the harness MCP server. Claude-specific
approval hooks do not apply. New chat messages wait for the next turn.
Running Codex jobs cannot accept steering messages. Resumed threads report
cumulative token usage and the CLI supplies no dollar cost.

## How it works

```
 Telegram / terminal ──> inbox (SQLite) ──> worker ──> runner: claude -p (the agent)
                              ^                │              │
          scheduler (timers) ─┘                │              └─> MCP server: send_message,
                                               v                  timers, approvals
                                       outbox ──> Telegram / terminal
```

We follow a simple "inbox" and "outbox" approach for inputting prompts into the harness, and outputting responses back to you.

## Layout

| Folder | What's in it |
|---|---|
| `harness/` | the always-on loop: `worker`, `scheduler`, `runner` (where Claude runs), `agent` (the only engine-specific code), `db`, `mcp_server`, plus `dream`, `commit`, `history`, `github` and `agentctl` |
| `channels/` | `telegram` and `console`: messages in, replies out |
| `web/` | the private sites (with their chat widget) and the secrets page |
| `onboarding/` | the setup wizard behind `./setup`, terminal and web |
| `agent/` | the agent's own workspace: `CLAUDE.md`, skills, settings, and (at runtime) its memory, sites and uploads |
| `bin/`, `config/` | the `with-secrets` wrapper, and Tailscale's serve config |

Run it with `docker compose up -d` after `./setup`. Poke it from the terminal with `docker compose exec worker python -m harness.agentctl watch` (or `say "hi"`, `inbox`, `timers`).

## Support

If you find this helpful, consider supporting on Patreon — it hosts all code, projects, slides, and write-ups from the YouTube channel.

[<img src="https://c5.patreon.com/external/logo/become_a_patron_button.png" alt="Become a Patron!" width="200">](https://www.patreon.com/NeuralBreakdownwithAVB)

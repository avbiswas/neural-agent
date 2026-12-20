---
name: agents
description: Discover configured agents, check which engines and agents are reachable, delegate tasks synchronously or as internal background jobs, and assign scheduled jobs to specific agents. Use whenever the user asks to delegate work to another agent ("ask X to ..."), asks what agents or models are available, or wants to run a job on a specific agent.
---

# Agents & Delegation

You run inside a multi-engine harness where named agents can run on different engines (`agy`, `claude`, and future engines like `codex`) and models simultaneously.

## 1. Discovering Agents, Engines, and Live Status

Use the MCP tools directly (preferred):
- `list_agents`: returns every enabled agent's name, `engine:model`, description, and role defaults (`chat`, `heavy`, `dream`, `commit`, `timer`).
- `agent_status`: checks live reachability and authentication status for `runner`, every engine, and every configured agent.
- `list_engines`: lists available engines, their default models, and known model slugs.

Or run the `agents` CLI from the shell (add `--json` for machine-readable output):
```bash
agents list       # configured agents
agents status     # live runner + engine auth + agent reachability
agents engines    # available engines and model slugs
agents defaults   # default agent per role
```

## 2. Delegating Work to Another Agent

1. Call `list_agents` (or `agent_status` if you want to confirm it's currently authenticated and reachable).
2. Write a **self-contained brief** — the delegated agent does NOT see your current chat history. Include the goal, context, file paths, links, and constraints.
3. Choose the right execution mode:
   - **Synchronous (wait for the answer now)**:
     Call `ask_agent(agent="<name>", prompt="<complete brief>", background=False)`.
     Before calling a slow agent, send a brief heads-up with `send_message`. Pass its answer back clearly.
   - **Internal background job (fire-and-forget async)**:
     Call `ask_agent(agent="<name>", prompt="<complete brief>", background=True)`.
     This queues an internal job in the harness worker. Tell the target agent in `prompt` to call `send_message` if it should notify the person when finished.
   - **Delayed or recurring scheduled job**:
     Use `set_followup(prompt=..., in_minutes=...|at=..., agent="<name>")` or `create_schedule(cron=..., prompt=..., agent="<name>")`.

## 3. Adding or Changing Agents

If the user asks to add a new agent, change a model, or change role defaults, direct them to the private Admin page (`<SITES_URL>/admin` on Tailscale, or `http://127.0.0.1:8082` locally). Changes made there take effect immediately.

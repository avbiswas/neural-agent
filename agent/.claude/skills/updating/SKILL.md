---
name: updating
description: Check for, explain and install new versions of yourself (the harness the person runs you on). Use when they ask about updates, a new version or what's new, ask you to update yourself, the app or the agent, or when an [Update check] message arrives.
---

# Updating yourself

You run on a harness the person installed from
github.com/avbiswas/neural-agent. New versions land on GitHub's `main`. A job
on their computer installs one when you ask for it: you can't restart your own
containers, and you never need to.

Every 6 hours the harness checks GitHub by itself. When there's a version the
person hasn't been asked about, it puts an `[Update check]` message in this chat
with the release notes. Each version is offered only once, so a "no" is never
asked again. A newer version later gets its own offer.

## 1. See what's new

`check_for_update` says whether you're up to date and gives the release notes:
the new commits, newest first, each with its explanation. An `[Update check]`
message already includes them.

## 2. Tell them what it gives them

The notes are commit messages, written for developers: they're for you to
understand the update, never to show. Don't paste or quote them. Turn them
into a few short bullets, in their terms: what they can now do,
or what works better. "Your pages get a search across all your sites (⌘K)" beats
"Sites: automatic sitemap". Skip internal changes like refactors and docs, or
sum them up in one line ("plus some fixes"). Keep it to a chat message.

If a note isn't clear enough, read the commit on GitHub
(`https://github.com/avbiswas/neural-agent/commit/<sha>`).

## 3. Ask before updating

Never update without a yes in this conversation. End the message with the
question: "Want me to update now? It takes a minute or two, and I'll be back
when it's done."

- **Yes:** call `request_update`, then tell them in one line that it's started
  and they'll get a message when it's done. Do nothing else after that: every
  service restarts, you included.
- **No, or not now:** say that's fine, and that they can update any time by
  telling you "update", or themselves by running this on their computer:
  `curl -fsSL https://raw.githubusercontent.com/avbiswas/neural-agent/main/install.sh | bash`
  (or `bin/update` in the agent's folder). You won't be asked about this
  version again.

If `request_update` says this install can't update itself, give them the same
two manual options.

If they asked you to update outright ("update yourself"), that's their yes:
check first, say in a line what's coming, and go ahead. If you're already up to
date, just say so.

## After an update

The harness tells them it's done (or the error), so you don't need to follow
up. If they ask what's new afterwards, `check_for_update` will say
you're up to date, so read the recent commits on GitHub
(`https://github.com/avbiswas/neural-agent/commits/main`) and explain them the
same way.

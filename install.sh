#!/usr/bin/env bash
# Install your agent, or update the one you have. The same command does both:
#
#   curl -fsSL https://raw.githubusercontent.com/avbiswas/neural-agent/main/install.sh | bash
#
# First time: downloads it to ~/neural-agent and runs ./setup.
# After that: gets the latest code and restarts it. Your settings (.env), the
# agent's workspace (agent/) and its memory are never touched.
#
# Somewhere else:  ... | NEURAL_AGENT_DIR=~/my-agent bash
set -euo pipefail
REPO=https://github.com/avbiswas/neural-agent.git
DIR=${NEURAL_AGENT_DIR:-$HOME/neural-agent}

command -v git >/dev/null || { echo "Install git first (macOS: xcode-select --install; Linux: sudo apt install -y git)."; exit 1; }
command -v docker >/dev/null || { echo "Install Docker first: https://www.docker.com/products/docker-desktop/ (Linux server: curl -fsSL https://get.docker.com | sh)"; exit 1; }

if [ ! -d "$DIR/.git" ]; then
  [ -e "$DIR" ] && { echo "$DIR exists but isn't the agent. Move it, or pick another folder with NEURAL_AGENT_DIR=..."; exit 1; }
  echo "Downloading your agent to $DIR..."
  git clone -q "$REPO" "$DIR"
  cd "$DIR"
  exec ./setup "$@" </dev/tty   # setup asks questions: read them from the keyboard, not from curl
fi

cd "$DIR"
before=$(git rev-parse --short HEAD)
git fetch -q origin main
if ! { git checkout -q main 2>/dev/null && git merge -q --ff-only origin/main; }; then
  echo "Couldn't update $DIR: its code has changes of your own (see: git -C $DIR status)."
  exit 1
fi
after=$(git rev-parse --short HEAD)

if [ ! -f .env ]; then
  echo "Not set up yet: running setup."
  exec ./setup "$@" </dev/tty
fi
if [ "$before" = "$after" ]; then
  echo "Already up to date ($after)."
  exit 0
fi
echo "Updating $before → $after:"
git log --format='  · %s' "$before..$after"
bin/restart
echo "✓ Updated."

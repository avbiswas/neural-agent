"""The runner: the only place the agent (claude) runs. In Docker it has its
own container, with the workspace and the agent's home, and nothing else: no
database, no Telegram token, no keys of yours.

The worker connects, sends claude's arguments as one JSON line, and from then
on the connection is claude's stdin and stdout. {"type": "close_stdin"} closes
claude's stdin (the turn is over); hanging up cancels it, tools and all.

    uv run python -m harness.runner
"""
import json
import os
import shutil
import signal
import socket
import socketserver
import subprocess
import threading

from harness.agent import WORKSPACE, agent_env, prepare_home
from harness.backends import supervise

HOST = os.environ.get("RUNNER_HOST", "127.0.0.1")  # 0.0.0.0 in Docker (compose network only)
# The real claude, found on our own PATH, not the agent's: there `claude` is bin/claude, for its terminal.
CLAUDE = shutil.which("claude") or "claude"


class Run(socketserver.StreamRequestHandler):
    def handle(self):
        args = json.loads(self.rfile.readline())
        prepare_home()
        claude = subprocess.Popen([CLAUDE, *args], cwd=WORKSPACE, env=agent_env(),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  start_new_session=True)  # its own group, so we can kill its tools too
        print(f"runner: claude started (pid {claude.pid})")

        def to_claude():  # worker -> claude
            for line in self.rfile:
                if json.loads(line).get("type") == "close_stdin":
                    claude.stdin.close()
                else:
                    claude.stdin.write(line)
                    claude.stdin.flush()
            # The worker hung up. If claude is still going, that's a cancel
            # (timeout): kill it and anything it started, even if it's silent.
            if claude.poll() is None:
                os.killpg(claude.pid, signal.SIGKILL)
        threading.Thread(target=to_claude, daemon=True).start()

        try:
            for line in claude.stdout:  # claude -> worker
                self.wfile.write(line)
        finally:
            # The worker hung up (timeout, cancel) or claude finished: make sure it's
            # gone, and so is anything it left running (`cmd &`). Its tools are in its
            # process group; a program that starts its own session (neural-swarm runs)
            # is on its own, and isn't stopped here.
            try:
                os.killpg(claude.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            print(f"runner: claude finished (exit {claude.wait()})")
            try:  # hang up now: to_claude still holds the socket, so closing alone won't
                self.request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # the worker already did


supervise()  # the sites' own servers (see backends.py)
socketserver.ThreadingTCPServer.allow_reuse_address = True
print(f"runner: waiting for the worker on {HOST}:9000")
socketserver.ThreadingTCPServer((HOST, 9000), Run).serve_forever()

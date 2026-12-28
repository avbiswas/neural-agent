"""The runner: the only place the agent CLI runs. In Docker it has its own
container, with the workspace and the agent's home, and nothing else: no
database, no Telegram token, no keys of yours.

The worker connects, sends a JSON header:
    {"engine": "agy", "args": [...], "mcp_url": "http://mcp:8001/mcp"}
(or a legacy JSON list of Claude args), and from then on the connection is the
CLI process's stdin and stdout. {"type": "close_stdin"} closes stdin (the turn
is over); hanging up cancels it, tools and all.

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

from harness.agent import AGENT_HOME, MCP_URL, WORKSPACE, agent_env, load_config, prepare_home
from harness.backends import supervise
from harness.engines import ENGINES, get_engine
from harness.site_ai import play as play_site_ai

HOST = os.environ.get("RUNNER_HOST", "127.0.0.1")  # 0.0.0.0 in Docker (compose network only)


class Run(socketserver.StreamRequestHandler):
    def handle(self):
        header = json.loads(self.rfile.readline())
        if isinstance(header, dict) and header.get("type") == "codex_models":
            engine = ENGINES["codex"]
            catalog = engine.model_catalog(AGENT_HOME)
            reply = {"labels": catalog, "default_model": engine.resolve_model(None, load_config())}
            self.wfile.write((json.dumps(reply) + "\n").encode())
            return
        if isinstance(header, dict) and header.get("type") == "health":
            config = load_config()
            engines = {name: eng.health_check(AGENT_HOME, config) for name, eng in ENGINES.items()}
            self.wfile.write((json.dumps({"ok": True, "engines": engines}) + "\n").encode())
            self.wfile.flush()
            return
        if isinstance(header, dict) and header.get("type") in ("site_ai", "haiku"):
            self.wfile.write((json.dumps(play_site_ai(header)) + "\n").encode())
            return
        if isinstance(header, list):
            engine_name, args, mcp_url = "claude", header, MCP_URL
        else:
            engine_name = header.get("engine")
            args = header["args"]
            mcp_url = header.get("mcp_url") or MCP_URL

        engine = get_engine(engine_name)
        prepare_home(engine, mcp_url=mcp_url)
        # Resolve on runner's own PATH (not AGENT_BIN, where bin/claude lives for the agent's terminal).
        binary = shutil.which(engine.binary) or engine.binary
        proc = subprocess.Popen([binary, *args], cwd=WORKSPACE, env=agent_env(engine),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                start_new_session=True)  # its own group, so we can kill its tools too
        print(f"runner: {engine.name} started (pid {proc.pid})")

        def to_proc():  # worker -> agent CLI
            for line in self.rfile:
                try:
                    msg = json.loads(line)
                except ValueError:
                    msg = {}
                if not engine.streaming_input:
                    if not proc.stdin.closed:
                        proc.stdin.write(msg["text"].encode())
                        proc.stdin.close()
                elif msg.get("type") == "close_stdin":
                    proc.stdin.close()
                else:
                    proc.stdin.write(line)
                    proc.stdin.flush()
            # The worker hung up. If the agent is still going, that's a cancel
            # (timeout): kill it and anything it started, even if it's silent.
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)

        threading.Thread(target=to_proc, daemon=True).start()

        try:
            for line in proc.stdout:  # agent CLI -> worker
                self.wfile.write(line)
        finally:
            # Make sure the CLI and anything it left in its process group are gone.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            print(f"runner: {engine.name} finished (exit {proc.wait()})")
            try:  # hang up now: to_proc still holds the socket, so closing alone won't
                self.request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # the worker already did


supervise()  # the sites' own servers (see backends.py)
socketserver.ThreadingTCPServer.allow_reuse_address = True
print(f"runner: waiting for the worker on {HOST}:9000")
socketserver.ThreadingTCPServer((HOST, 9000), Run).serve_forever()

"""The runner: the only place the agent (claude) runs. In Docker it has its
own container, with the workspace and the agent's home, and nothing else: no
database, no Telegram token, no keys of yours.

The worker connects, sends claude's arguments as one JSON line, and then
streams prompts and results. A close_stdin message ends input gracefully;
disconnecting cancels the process, even when it isn't producing output.

    uv run python -m harness.runner
"""
import json
import os
import signal
import socket
import socketserver
import subprocess
import threading

from harness.agent import WORKSPACE, agent_env, prepare_home

HOST = os.environ.get("RUNNER_HOST", "127.0.0.1")  # 0.0.0.0 in Docker (compose network only)


class Run(socketserver.StreamRequestHandler):
    def handle(self):
        args = json.loads(self.rfile.readline())
        prepare_home()
        claude = subprocess.Popen(["claude", *args], cwd=WORKSPACE, env=agent_env(),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  start_new_session=True)
        print(f"runner: claude started (pid {claude.pid})")

        stopped = threading.Event()
        stop_lock = threading.Lock()

        def stop():
            # Kill the whole group: tools can inherit stdout and keep the
            # output loop blocked even after Claude itself has exited.
            with stop_lock:
                if not stopped.is_set():
                    stopped.set()
                    claude.poll()  # reap an exited leader before signalling its group
                    try:
                        os.killpg(claude.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except PermissionError as error:
                        # macOS may report EPERM for a group whose last
                        # process exited between poll() and killpg().
                        try:
                            claude.wait(timeout=0.1)
                        except subprocess.TimeoutExpired:
                            raise error

        def to_claude():
            try:
                for line in self.rfile:
                    if json.loads(line).get("type") == "close_stdin":
                        claude.stdin.close()
                    else:
                        claude.stdin.write(line)
                        claude.stdin.flush()
            except (OSError, ValueError):
                pass  # broken pipe, invalid input, or the worker disconnected
            finally:
                stop()

        reader = threading.Thread(target=to_claude, daemon=True)
        reader.start()

        try:
            for line in claude.stdout:  # claude -> worker
                self.wfile.write(line)
        finally:
            stop()
            # Wake the input thread when Claude exits before the worker does.
            try:
                self.request.shutdown(socket.SHUT_RD)
            except OSError:
                pass
            reader.join()
            try:
                claude.stdin.close()
            except OSError:
                pass  # pending pipe data may fail to flush after cancellation
            claude.stdout.close()
            print(f"runner: claude finished (exit {claude.wait()})")


if __name__ == "__main__":
    socketserver.ThreadingTCPServer.allow_reuse_address = True
    print(f"runner: waiting for the worker on {HOST}:9000")
    socketserver.ThreadingTCPServer((HOST, 9000), Run).serve_forever()

"""Exercise worker/runner cancellation without Claude, Docker or credentials.

Run with: python -m unittest discover -s tests -v
"""
import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from harness import agent, runner


POPEN = subprocess.Popen
FAKE_CLAUDE = r'''
import json
import subprocess
import sys
import time
from pathlib import Path

mode, ready = sys.argv[1:]
if mode == "descendant":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path(ready).write_text(str(child.pid))
else:
    Path(ready).write_text("ready")

def result(text):
    print(json.dumps({"type": "result", "result": text, "session_id": "test-session",
                      "usage": {"input_tokens": 1, "output_tokens": 1,
                                "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}),
          flush=True)

if mode in ("silent", "descendant"):
    time.sleep(60)
elif mode == "malformed":
    print("not JSON", flush=True)
    time.sleep(60)
elif mode == "no-result":
    pass
else:
    messages = [json.loads(sys.stdin.readline())["message"]["content"]]
    result("first result")
    # The runner must close stdin, not kill us: more output is still due.
    for line in sys.stdin:
        messages.append(json.loads(line)["message"]["content"])
    time.sleep(0.05)
    result(" | ".join(messages))
'''


def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def alive(pid):
    # A killed orphan may briefly be a zombie awaiting reaping on Linux.
    status = Path(f"/proc/{pid}/stat")
    try:
        if status.exists() and status.read_text().split(") ", 1)[1].startswith("Z"):
            return False
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        self.errors.append(sys.exception())


@unittest.skipUnless(os.name == "posix", "runner process groups target the POSIX Docker runtime")
class CancellationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.ready = Path(self.directory.name) / "ready"
        self.mode = "silent"
        self.processes = []
        self.connections = []
        self.started = threading.Event()
        self.server = Server(("127.0.0.1", 0), runner.Run)
        self.server.errors = []
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.addCleanup(self.stop_server)

        def launch(*args, **kwargs):
            process = POPEN([sys.executable, "-u", "-c", FAKE_CLAUDE, self.mode, str(self.ready)],
                            cwd=kwargs["cwd"], env=kwargs["env"], stdin=kwargs["stdin"],
                            stdout=kwargs["stdout"], start_new_session=kwargs.get("start_new_session", False))
            self.processes.append(process)
            self.started.set()
            return process

        self.addCleanup(self.kill_remaining)
        for target, value in (("prepare_home", lambda: None),
                              ("agent_env", lambda: dict(os.environ)),
                              ("WORKSPACE", Path(self.directory.name))):
            patcher = patch.object(runner, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(runner.subprocess, "Popen", side_effect=launch)
        patcher.start()
        self.addCleanup(patcher.stop)

        connect = socket.create_connection
        def tracked_connect(*args, **kwargs):
            connection = connect(*args, **kwargs)
            self.connections.append(connection)
            return connection
        for target, value in (("RUNNER", f"127.0.0.1:{self.server.server_address[1]}"),
                              ("RUN_TIMEOUT", 5)):
            patcher = patch.object(agent, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(agent.socket, "create_connection", side_effect=tracked_connect)
        patcher.start()
        self.addCleanup(patcher.stop)

    def kill_remaining(self):
        for process in self.processes:
            process.poll()
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                if process.poll() is None:
                    raise
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)

    def stop_server(self):
        for connection in self.connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=3)

    def assert_stopped(self):
        self.assertTrue(self.started.wait(1), "runner did not launch a process")
        self.assertTrue(wait_for(lambda: all(p.poll() is not None for p in self.processes)),
                        "runner left an agent process running")

    def assert_connections_closed(self):
        self.assertTrue(self.connections)
        for connection in self.connections:
            self.assertEqual(connection.fileno(), -1, "socket or makefile reference leaked")

    def test_timeout_stops_silent_agent_and_closes_socket_files(self):
        with patch.object(agent, "RUN_TIMEOUT", 0.5):
            with self.assertRaisesRegex(RuntimeError, "agent timed out"):
                agent.run_agent("hello")
        self.assert_stopped()
        self.assert_connections_closed()

    def test_worker_disconnect_stops_silent_agent(self):
        connection = socket.create_connection(self.server.server_address)
        connection.sendall(b"[]\n")
        self.assertTrue(wait_for(self.ready.exists))
        connection.shutdown(socket.SHUT_RDWR)
        connection.close()
        self.assert_stopped()

    def test_timeout_kills_tool_descendant_too(self):
        self.mode = "descendant"
        with patch.object(agent, "RUN_TIMEOUT", 0.5):
            with self.assertRaisesRegex(RuntimeError, "agent timed out"):
                agent.run_agent("hello")
        self.assertTrue(self.ready.exists(), "fake tool did not start")
        child_pid = int(self.ready.read_text())
        self.assert_stopped()
        self.assertTrue(wait_for(lambda: not alive(child_pid)), "tool subprocess survived cancellation")
        self.assert_connections_closed()

    def test_disconnect_still_cancels_after_graceful_stdin_close(self):
        connection = socket.create_connection(self.server.server_address)
        connection.sendall(b'[]\n{"type": "close_stdin"}\n')
        self.assertTrue(wait_for(self.ready.exists))
        self.assertIsNone(self.processes[0].poll())
        connection.shutdown(socket.SHUT_RDWR)
        connection.close()
        self.assert_stopped()

    def test_normal_completion_drains_results_after_stdin_closes(self):
        self.mode = "normal"
        result = agent.run_agent("hello")
        self.assertEqual(result["text"], "first result\n\nhello")
        self.assertEqual(result["session_id"], "test-session")
        self.assertEqual(result["input_tokens"], 2)
        self.assert_stopped()
        self.assert_connections_closed()
        self.assertFalse(self.server.errors)

    def test_steered_prompt_is_drained_before_shutdown(self):
        self.mode = "normal"
        pending = ["follow up"]
        def more_messages():
            messages, pending[:] = pending[:], []
            return messages
        result = agent.run_agent("hello", more_messages=more_messages)
        self.assertEqual(result["text"], "first result\n\nhello | follow up")
        self.assert_stopped()
        self.assert_connections_closed()

    def test_callback_exception_cancels_agent(self):
        self.mode = "normal"
        def on_event(event):
            raise ValueError("callback failed")
        with self.assertRaisesRegex(ValueError, "callback failed"):
            agent.run_agent("hello", on_event=on_event)
        self.assert_stopped()
        self.assert_connections_closed()

    def test_invalid_output_cancels_agent(self):
        self.mode = "malformed"
        with self.assertRaises(json.JSONDecodeError):
            agent.run_agent("hello")
        self.assert_stopped()
        self.assert_connections_closed()

    def test_exit_without_result_cleans_up(self):
        self.mode = "no-result"
        with self.assertRaisesRegex(RuntimeError, "agent exited without a result"):
            agent.run_agent("hello")
        self.assert_stopped()
        self.assert_connections_closed()


if __name__ == "__main__":
    unittest.main()

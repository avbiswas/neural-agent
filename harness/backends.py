"""Site backends: long-running servers the agent writes for its sites.

A site that needs a server says so in sites/<name>/site.json:

    {"setup": "npm ci && npm run build",   # optional, runs once per start
     "backend": "npm start",               # the server; listen on $PORT
     "routes": "api"}                      # "api": only /<name>/api/... goes to it
                                           # "all": the whole site does
This runs inside the runner (the agent's sandbox): it starts each backend,
restarts it when it dies or site.json changes, and stops it when the site goes.
Ports are written to sites-data/.backends.json, where the sites server reads
them to forward requests. Output goes to sites-data/<name>/backend.log.

Nothing here installs anything: tools a backend needs (node, say) live in the
agent's home, which survives restarts.
"""
import atexit
import json
import os
import signal
import socket
import subprocess
import threading
import time

from harness.agent import AGENT_HOME, WORKSPACE

SITES = WORKSPACE / "sites"
DATA = WORKSPACE / "sites-data"
TABLE = DATA / ".backends.json"
FIRST_PORT = 9100
running = {}  # site -> {"proc", "spec", "port", "started"}
failures = {}  # site -> (spec, crashes in a row): each retry waits twice as long


def spec_of(folder):
    try:
        spec = json.loads((folder / "site.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(spec, dict) or not spec.get("backend"):
        return None
    return {**spec, "_touched": (folder / "site.json").stat().st_mtime}  # touch site.json to restart


def env_for(site, port):
    """Only what a server needs: none of the agent's logins. Keys go through with-secrets."""
    home = str(AGENT_HOME)
    return {"PATH": f"{home}/.local/bin:{home}/.local/node/bin:/app/.venv/bin:/usr/local/bin:/usr/bin:/bin",
            "HOME": home, "TZ": os.environ.get("TZ", "UTC"), "PORT": str(port), "HOST": "0.0.0.0",
            "SITE": site, "DATA_DIR": str(DATA / site), "BASE_PATH": f"/{site}",
            # The sites server, for _notify / _data / _state from the backend itself.
            "SITES_API": os.environ.get("SITES_API", "http://127.0.0.1:8080"),
            "NODE_ENV": "production"}


def start(site, spec, port):
    folder, data = SITES / site, DATA / site
    data.mkdir(parents=True, exist_ok=True)
    log = open(data / "backend.log", "ab")
    # setup and backend in one shell, so a failed setup shows up as a dead backend
    command = f"{spec['setup']} && exec {spec['backend']}" if spec.get("setup") else f"exec {spec['backend']}"
    log.write(f"\n--- {time.strftime('%F %T')} starting on port {port}: {command}\n".encode())
    log.flush()
    proc = subprocess.Popen(["sh", "-c", command], cwd=folder, env=env_for(site, port),
                            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    running[site] = {"proc": proc, "spec": spec, "port": port, "started": time.time()}
    print(f"backends: {site} started on {port} (pid {proc.pid})")


def free(port):
    """Nothing else (say, a server the agent started by hand) is using the port."""
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


def stop(site):
    proc = running.pop(site)["proc"]
    try:
        os.killpg(proc.pid, 15)
        proc.wait(5)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(proc.pid, 9)
        except ProcessLookupError:
            pass
    print(f"backends: {site} stopped")


def check():
    DATA.mkdir(exist_ok=True)
    wanted = {f.name: s for f in SITES.iterdir() if f.is_dir() and (s := spec_of(f))} if SITES.exists() else {}
    for site in [s for s in running if s not in wanted or running[s]["spec"] != wanted[s]]:
        stop(site)
    for site, info in list(running.items()):
        if info["proc"].poll() is None:
            if time.time() - info["started"] > 600:
                failures.pop(site, None)  # up for 10 minutes: it's healthy again
            continue
        spec, crashes = failures.get(site, (info["spec"], 0))
        if spec != info["spec"]:
            crashes = 0  # a new site.json gets a fresh start
        wait = min(60 * 2 ** crashes, 3600)  # 1, 2, 4 ... minutes, at most an hour (setup reruns each time)
        if time.time() - info["started"] > wait:
            failures[site] = (info["spec"], crashes + 1)
            running.pop(site)
    used = {i["port"] for i in running.values()}
    for site, spec in wanted.items():
        if site not in running:
            port = next(p for p in range(FIRST_PORT, FIRST_PORT + 1000) if p not in used and free(p))
            used.add(port)
            start(site, spec, port)
    table = {s: {"port": i["port"], "routes": i["spec"].get("routes", "api"),
                 "up": i["proc"].poll() is None,
                 "crashes": failures[s][1] if s in failures and failures[s][0] == i["spec"] else 0}
             for s, i in running.items()}
    try:
        current = json.loads(TABLE.read_text())
    except (OSError, ValueError):
        current = None
    if current != table:
        temp = TABLE.with_suffix(".tmp")
        temp.write_text(json.dumps(table, indent=1))
        temp.replace(TABLE)  # the sites server never reads half a table


def supervise():
    # No orphans when the runner stops: on exit, and on the SIGTERM docker stop sends.
    atexit.register(lambda: [stop(site) for site in list(running)])
    signal.signal(signal.SIGTERM, lambda *_: exit(0))
    def loop():
        while True:
            try:
                check()
            except Exception as error:  # never take the runner down
                print(f"backends: {error}")
            time.sleep(3)
    threading.Thread(target=loop, daemon=True).start()

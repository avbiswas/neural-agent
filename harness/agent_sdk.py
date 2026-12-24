"""Python SDK and CLI for inspecting configured agents, engines, models,
defaults, and live reachability.

Usable both from harness services (direct registry + runner socket) and from
inside the isolated runner container (via ADMIN_URL).

    agents list [--json]
    agents engines [--json]
    agents status [--json]
    agents defaults [--json]
"""
import json
import os
import socket
import sys
import urllib.error
import urllib.request

from harness import registry
from harness.engines import ENGINES

RUNNER = os.environ.get("RUNNER", "127.0.0.1:9000")
ADMIN_URL = os.environ.get("ADMIN_URL", "")


def _get_json(url: str, timeout: float = 10.0) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except (OSError, ValueError, urllib.error.URLError):
        return None


def runner_health(timeout: float = 15.0) -> dict:
    """Query runner:9000 for live engine binary + auth status."""
    return _runner_request("health", timeout)


def _runner_request(kind: str, timeout: float) -> dict:
    host, port = RUNNER.split(":")
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((json.dumps({"type": kind}) + "\n").encode())
            line = sock.makefile("r").readline()
            return json.loads(line) if line else {"ok": False, "error": "empty response from runner", "engines": {}}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc), "engines": {}}


def get_registry() -> dict:
    """Return {'defaults': {...}, 'agents': {...}} from local file or ADMIN_URL."""
    if registry.REGISTRY_PATH.exists():
        return registry.load_registry()
    if ADMIN_URL:
        remote = _get_json(f"{ADMIN_URL.rstrip('/')}/api/agents")
        if remote:
            return remote
    return registry.load_registry()


def get_engines() -> dict:
    """Return available engines, default models, aliases, and known model slugs."""
    if ADMIN_URL and not registry.REGISTRY_PATH.exists():
        remote = _get_json(f"{ADMIN_URL.rstrip('/')}/api/engines")
        if remote:
            return remote
    return runner_engines()


def runner_engines() -> dict:
    engines = {
        name: {
            "binary": eng.binary,
            "default_model": eng.default_model,
            "aliases": eng.model_aliases,
            "models": eng.known_models(),
        }
        for name, eng in sorted(ENGINES.items())
    }
    catalog = _runner_request("codex_models", 8)
    labels = catalog.get("labels", {})
    codex = engines["codex"]
    codex.update(labels=labels, models=list(labels),
                 default_model=catalog.get("default_model", codex["default_model"]))
    return engines


def get_status() -> dict:
    """Return live reachability for runner, every engine, and every configured agent."""
    if ADMIN_URL and not registry.REGISTRY_PATH.exists():
        remote = _get_json(f"{ADMIN_URL.rstrip('/')}/api/status", timeout=20.0)
        if remote:
            return remote
    reg = get_registry()
    health = runner_health()
    eng_status = health.get("engines") or {}
    agents_out = {}
    for name, cfg in sorted(reg["agents"].items()):
        eh = eng_status.get(cfg["engine"], {})
        enabled = cfg.get("enabled", True)
        reachable = bool(health.get("ok") and enabled and eh.get("installed") and eh.get("authenticated"))
        agents_out[name] = {
            "engine": cfg["engine"],
            "model": cfg["model"],
            "enabled": enabled,
            "reachable": reachable,
            "detail": "disabled" if not enabled else (eh.get("detail") or health.get("error") or "unknown"),
        }
    return {
        "runner_ok": bool(health.get("ok")),
        "runner_error": health.get("error", ""),
        "engines": eng_status,
        "defaults": reg["defaults"],
        "agents": agents_out,
    }


def _print_cli(cmd: str, as_json: bool) -> int:
    if cmd == "list":
        reg = get_registry()
        if as_json:
            print(json.dumps(reg, indent=2))
            return 0
        for name, cfg in sorted(reg["agents"].items()):
            state = "enabled" if cfg.get("enabled", True) else "disabled"
            desc = f" — {cfg['description']}" if cfg.get("description") else ""
            print(f"{name:16} {cfg['engine']}:{cfg['model']} [{state}]{desc}")
        return 0
    if cmd == "defaults":
        defaults = get_registry()["defaults"]
        if as_json:
            print(json.dumps(defaults, indent=2))
            return 0
        for role, target in defaults.items():
            print(f"{role:10} -> {target}")
        return 0
    if cmd == "engines":
        engines = get_engines()
        if as_json:
            print(json.dumps(engines, indent=2))
            return 0
        for name, info in engines.items():
            print(f"{name} (default: {info['default_model']})")
            print(f"  models: {', '.join(info['models'])}")
        return 0
    if cmd == "status":
        st = get_status()
        if as_json:
            print(json.dumps(st, indent=2))
            return 0
        print(f"runner: {'up' if st['runner_ok'] else 'DOWN (' + st['runner_error'] + ')'}")
        for name, info in st["agents"].items():
            mark = "OK" if info["reachable"] else "UNAVAILABLE"
            print(f"  {name:16} {info['engine']}:{info['model']:26} [{mark}] {info['detail']}")
        return 0
    print(__doc__.strip())
    return 1


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--json"]
    as_json = "--json" in sys.argv[1:]
    sys.exit(_print_cli(args[0] if args else "list", as_json))

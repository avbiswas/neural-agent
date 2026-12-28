"""Minimal stdio MCP server for Claude site AI sessions (see harness/site_ai.py).

    python -m harness.site_ai_mcp <config.json> <role>

Exposes only the role's declared JSON-schema tools and replies "ok" to each
call; site_ai.py reads the structured tool call from the CLI stream.
"""
import json
import sys

tools = json.load(open(sys.argv[1]))[sys.argv[2]]["tools"]
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue  # a notification
    method, reply = message.get("method"), {"jsonrpc": "2.0", "id": message["id"]}
    if method == "initialize":
        reply["result"] = {"protocolVersion": message["params"]["protocolVersion"],
                           "capabilities": {"tools": {}}, "serverInfo": {"name": "site_ai", "version": "1"}}
    elif method == "tools/list":
        reply["result"] = {"tools": tools}
    elif method == "tools/call":
        reply["result"] = {"content": [{"type": "text", "text": "ok"}]}
    elif method == "ping":
        reply["result"] = {}
    else:
        reply["error"] = {"code": -32601, "message": "Unknown method"}
    print(json.dumps(reply), flush=True)

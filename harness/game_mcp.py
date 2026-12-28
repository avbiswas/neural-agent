"""The MCP server a game's Haiku answers through (stdio; started by the claude CLI, see haiku.py).

    python game_mcp.py <haiku.json> <role>

It offers the role's tools and says "ok" to every call. The runner reads the
call itself from the CLI's output and passes it on to the page.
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
                           "capabilities": {"tools": {}}, "serverInfo": {"name": "game", "version": "1"}}
    elif method == "tools/list":
        reply["result"] = {"tools": tools}
    elif method == "tools/call":
        reply["result"] = {"content": [{"type": "text", "text": "ok"}]}
    elif method == "ping":
        reply["result"] = {}
    else:
        reply["error"] = {"code": -32601, "message": "Unknown method"}
    print(json.dumps(reply), flush=True)

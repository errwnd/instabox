#!/usr/bin/env python3
"""MCP server for sb: lets an agent (e.g. Claude) create and use sandboxes. Stdlib only.

Talks to the dashboard's HTTP API. Configure with environment variables:
    SB_URL           dashboard address (default http://127.0.0.1:8080)
    SB_UI_PASSWORD   dashboard password (default: read from /etc/sb.conf)
Add to Claude Code:
    claude mcp add sb -- /path/to/mcp_server.py
"""
import base64, json, os, sys, urllib.error, urllib.parse, urllib.request

conf = {}
try:
    for line in open("/etc/sb.conf"):
        k, sep, v = line.strip().partition("=")
        if sep and not k.startswith("#"):
            conf[k] = v.strip().strip('"')
except OSError:
    pass
URL = os.environ.get("SB_URL", f"http://127.0.0.1:{conf.get('SB_UI_PORT', '8080')}").rstrip("/")
PASSWORD = os.environ.get("SB_UI_PASSWORD", conf.get("SB_UI_PASSWORD", ""))


def api(method, path, body=None, raw=False, timeout=3700):
    data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
    req = urllib.request.Request(URL + path, data=data, method=method, headers={"X-SB": "1"})
    if PASSWORD:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = r.read()
    except urllib.error.HTTPError as e:
        out = e.read()
        raise RuntimeError(out.decode(errors="replace") or str(e))
    return out if raw else json.loads(out or b"{}")


def q(path):
    return urllib.parse.quote(path, safe="")


def preview(name, port):
    d = api("GET", "/api/sandboxes")
    s = next((s for s in d["sandboxes"] if s["name"] == name), None)
    if not s:
        raise RuntimeError("no such sandbox")
    if not d.get("domain"):
        raise RuntimeError("preview addresses need SB_DOMAIN in /etc/sb.conf")
    return (f"http://{name}--{port}.{d['domain']}:{d['gateway_port']}/?sb_token={s['token']}")


NAME = {"type": "string", "description": "sandbox name: lowercase letters, digits, single hyphens"}
TOOLS = [
    ("list_sandboxes", "List sandboxes with their state.", {}, [],
     lambda a: [{k: s[k] for k in ("name", "state", "status", "outdated")} for s in api("GET", "/api/sandboxes")["sandboxes"]]),
    ("create_sandbox", "Create a sandbox: an isolated Debian machine with Node, Python, git, build tools, "
     "headless Chromium and sudo. Takes about 0.1 s.", {"name": NAME}, ["name"],
     lambda a: api("POST", f"/api/create/{a['name']}")["out"]),
    ("run_command", "Run a bash command in a sandbox as user dev (in /home/dev, login shell, sudo available). "
     "Starts the sandbox if stopped. Returns exit code, stdout and stderr.",
     {"name": NAME, "command": {"type": "string"},
      "timeout": {"type": "integer", "description": "seconds, default 120, max 3600"}}, ["name", "command"],
     lambda a: api("POST", f"/api/exec/{a['name']}", {"cmd": a["command"], "timeout": a.get("timeout", 120)})),
    ("read_file", "Read a file from a sandbox.", {"name": NAME, "path": {"type": "string"}}, ["name", "path"],
     lambda a: api("GET", f"/api/file/{a['name']}?path={q(a['path'])}", raw=True).decode(errors="replace")),
    ("write_file", "Write a file in a sandbox (parent folders are created).",
     {"name": NAME, "path": {"type": "string"}, "content": {"type": "string"}}, ["name", "path", "content"],
     lambda a: api("PUT", f"/api/file/{a['name']}?path={q(a['path'])}", a["content"].encode())),
    ("preview_url", "Get a browser address for a web server listening on PORT inside the sandbox.",
     {"name": NAME, "port": {"type": "integer"}}, ["name", "port"],
     lambda a: preview(a["name"], int(a["port"]))),
    ("stop_sandbox", "Stop a sandbox (files are kept).", {"name": NAME}, ["name"],
     lambda a: api("POST", f"/api/stop/{a['name']}")["out"] or "stopped"),
    ("remove_sandbox", "Remove a sandbox. Its home folder is kept and reattached if a sandbox with "
     "the same name is created again.", {"name": NAME}, ["name"],
     lambda a: api("POST", f"/api/rm/{a['name']}")["out"]),
]


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        result = {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "sb", "version": "1.0"}}
    elif method == "tools/list":
        result = {"tools": [{"name": n, "description": d,
                             "inputSchema": {"type": "object", "properties": p, "required": r}}
                            for n, d, p, r, _ in TOOLS]}
    elif method == "tools/call":
        p = msg.get("params", {})
        fn = next((f for n, _, _, _, f in TOOLS if n == p.get("name")), None)
        try:
            if not fn:
                raise RuntimeError(f"unknown tool {p.get('name')}")
            out = fn(p.get("arguments") or {})
            result = {"content": [{"type": "text", "text": out if isinstance(out, str) else json.dumps(out, indent=1)}]}
        except Exception as e:  # report to the agent instead of crashing the server
            result = {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True}
    elif method == "ping":
        result = {}
    elif mid is None:  # notifications need no reply
        return None
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


if __name__ == "__main__":
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            reply = handle(json.loads(line))
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if reply:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()

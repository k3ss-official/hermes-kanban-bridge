"""Portable Python 3 remote pull client and MCP stdio server. No Hermes dependency."""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Worker:
    def __init__(self, token_file, port=18763):
        token = Path(token_file).expanduser()
        if token.stat().st_mode & 0o077 or token.stat().st_uid != os.getuid():
            raise ValueError("Use a private token file (chmod 600)")
        self.key = token.read_text().strip()
        self.url = f"http://127.0.0.1:{int(port)}/v1/"
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        self.job = None

    def post(self, route, **body):
        req = urllib.request.Request(
            self.url + route,
            json.dumps(body).encode(),
            {"Content-Type": "application/json", "Authorization": "Bearer " + self.key},
        )
        try:
            with self.opener.open(req, timeout=20) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            e.close()
            raise RuntimeError(f"Bridge refused request ({e.code})") from None

    def claim(self):
        if self.job is None:
            self.job = self.post("claim")
        if self.job:
            return {k: v for k, v in self.job.items() if k not in ("lease", "cwd")}
        return None

    def update(self, action, text="", evidence=""):
        if not self.job:
            raise ValueError("Claim a job first")
        result = self.post(
            "update",
            lease=self.job["lease"],
            action=action,
            text=text,
            evidence=evidence,
        )
        if action in ("submit", "help", "block"):
            self.job = None
        return result


TOOLS = []
for verb, desc in {
    "claim": "Claim one job or return the current job. Heartbeat at the returned interval.",
    "heartbeat": "Extend the lease. Stop immediately if refused.",
    "progress": "Post a progress comment and extend the lease.",
    "submit": "Submit completed work for the configured review or completion policy.",
    "help": "Ask Director to reroute or assist. Ends this run.",
    "block": "Block for human input. Ends this run.",
}.items():
    props = (
        {}
        if verb in ("claim", "heartbeat")
        else {"text": {"type": "string", "maxLength": 24000}}
    )
    if verb == "submit":
        props["evidence"] = {"type": "string", "maxLength": 4000}
    TOOLS.append(
        {
            "name": "kanban_" + verb,
            "description": desc,
            "inputSchema": {
                "type": "object",
                "properties": props,
                "required": ["text"] if props else [],
                "additionalProperties": False,
            },
        }
    )


def handle(w, req):
    method = req["method"]
    params = req.get("params", {})
    if method == "initialize":
        versions = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
        v = params.get("protocolVersion")
        return {
            "protocolVersion": v if v in versions else versions[-1],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "hermes-worker", "version": "1.0.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method != "tools/call":
        raise KeyError(method)
    tool = next((t for t in TOOLS if t["name"] == params["name"]), None)
    if not tool:
        raise ValueError()
    action = tool["name"][7:]
    args = params.get("arguments", {})
    if not isinstance(args, dict) or set(args) - set(tool["inputSchema"]["properties"]):
        raise ValueError()
    try:
        result = w.claim() if action == "claim" else w.update(action, **args)
        return {"content": [{"type": "text", "text": json.dumps(result)}]}
    except (RuntimeError, ValueError, OSError) as e:
        return {"isError": True, "content": [{"type": "text", "text": str(e)}]}


def mcp(w):
    for line in sys.stdin:
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            req = json.loads(line)
            if "id" not in req:
                continue
            reply["id"] = req["id"]
            reply["result"] = handle(w, req)
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Unknown method or parameter"}
        except (TypeError, ValueError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--port", type=int, default=18763)
    args = parser.parse_args()
    mcp(Worker(args.token_file, args.port))

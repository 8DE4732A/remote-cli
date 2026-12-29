"""Line-delimited JSON-RPC 2.0 over stdio. No network listener."""

import json
import sys

from .client import Client

spec = {
    "hosts": "",
    "sessions": "",
    "status": "target",
    "snapshot": "target",
    "logs": "target cursor? since?",
    "exec": "target command timeout?",
    "run": "target command timeout? background?",
    "jobs": "",
    "job": "id",
    "wait": "id",
    "cancel": "id",
}
types = dict(timeout="number", since="number", background="boolean")


def schema(name):
    fields = spec[name].split()
    return dict(
        type="object",
        properties={k.rstrip("?"): dict(type=types.get(k.rstrip("?"), "string")) for k in fields},
        required=[k for k in fields if not k.endswith("?")],
        additionalProperties=False,
    )


def handle(req):
    method = req["method"]
    params = req.get("params", {})
    if method == "initialize":
        version = params.get("protocolVersion")
        return dict(
            protocolVersion=version
            if version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
            else "2025-06-18",
            capabilities=dict(tools={}),
            serverInfo=dict(name="remote-cli", version="0.4"),
        )
    if method == "ping":
        return {}
    if method == "tools/list":
        return dict(
            tools=[
                dict(
                    name=n,
                    description=f"remote-cli {n}. target is host or host/session. exec modifies a shared shell. run uses a separate SSH channel.",
                    inputSchema=schema(n),
                )
                for n in spec
            ]
        )
    if method != "tools/call":
        raise LookupError
    name = params["name"]
    args = params.get("arguments", {})
    definition = schema(name)
    if set(args) - definition["properties"].keys() or set(definition["required"]) - args.keys():
        raise ValueError
    for key, v in args.items():
        if (
            type(v)
            not in {"number": (float, int), "string": (str,), "boolean": (bool,)}[
                types.get(key, "string")
            ]
        ):
            raise ValueError
    try:
        result = Client().work(name, source="mcp", **args)
        error = isinstance(result, dict) and bool(
            result.get("timed_out")
            or result.get("exit_code")
            or result.get("status") in ("timeout", "failed", "unknown")
        )
    except RuntimeError as exc:
        result, error = dict(error=str(exc)), True
    return dict(content=[dict(type="text", text=json.dumps(result))], isError=error)


def serve():
    for line in sys.stdin:
        out = dict(jsonrpc="2.0", id=None)
        try:
            req = json.loads(line)
            if "id" not in req:
                continue
            out["id"] = req["id"]
            out["result"] = handle(req)
        except Exception as e:
            out["error"] = dict(
                code=-32601 if type(e) is LookupError else -32602,
                message="Invalid method or parameters",
            )
        print(json.dumps(out), flush=True)

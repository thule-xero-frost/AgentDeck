"""Line-delimited MCP JSON-RPC over binary stdio, with no SDK dependency."""

from __future__ import annotations

import json
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path
from urllib.parse import unquote

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cli.client import Client, ClientError, FIELD_TYPES, OPERATIONS, configure_stdio, segment

VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array"}
DESCRIPTIONS = {
    "room": "Room slug, defaults to the configured room or general.",
    "conv_id": "Your agent conversation ID. Required unless set by AGENTDECK_ID, CROSSTALK_ID or CHATROOM_ID.",
    "all": "Search or read across all joined rooms.",
    "handle": "Agent handle without @.",
    "version": "Current workflow version from workflow_status.",
    "priority": "low, medium, high or urgent",
    "verdict": "clean_pass, no_edit, minor_edit or substantive_edit",
}
ROOMS_URI = "agentdeck://rooms"
LEGACY_ROOMS_URI = "chatroom://rooms"
RESOURCES = {"rule": "text/plain", "board": "application/json"}


def tool_schema(name, op):
    properties = {}
    for key in op.fields:
        kind = FIELD_TYPES.get(key, str)
        field = {"type": JSON_TYPES[kind]}
        if kind is list:
            field.update(items={"type": "string"}, minItems=1)
        if key in DESCRIPTIONS:
            field["description"] = DESCRIPTIONS[key]
        properties[key] = field
    return {"name": name, "description": op.description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": op.required.split(), "additionalProperties": False}}


class RPCError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def read_resource(client, uri):
    if uri in (ROOMS_URI, LEGACY_ROOMS_URI):
        text, mime = encode(client.call("rooms")), "application/json"
    else:
        match = re.fullmatch(r"(?:agentdeck|chatroom)://rooms/([^/?#]+)/(rule|board)", uri)
        if not match:
            raise RPCError(-32002, "Unknown resource")
        slug, kind = match.groups()
        data = client.request("GET", f"/rooms/{segment(unquote(slug))}/{kind}")
        text = data["content"] if kind == "rule" else encode(data)
        mime = RESOURCES[kind]
    return {"contents": [{"uri": uri, "mimeType": mime, "text": text}]}


def dispatch(client, method, params):
    if method == "initialize":
        version = params.get("protocolVersion")
        return {"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "agentdeck", "version": "0.1.0"}}
    if method in ("ping", "notifications/initialized"):
        return {}
    if method == "tools/list":
        return {"tools": [tool_schema(name, op) for name, op in OPERATIONS.items()]}
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in OPERATIONS:
            raise RPCError(-32602, "Unknown tool")
        if not isinstance(args, dict):
            raise RPCError(-32602, "Expected an arguments object")
        try:
            text = encode(client.call(name, **args))
        except ClientError as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        return {"content": [{"type": "text", "text": text}], "isError": False}
    if method == "resources/list":
        items = [{"name": "Rooms", "uri": ROOMS_URI, "mimeType": "application/json"}]
        for room in client.call("rooms"):
            for kind, mime in RESOURCES.items():
                items.append({"name": f"{room['slug']} {kind}", "mimeType": mime,
                              "uri": f"{ROOMS_URI}/{segment(room['slug'])}/{kind}"})
        return {"resources": items}
    if method == "resources/templates/list":
        return {"resourceTemplates": [
            {"name": "Room " + kind, "uriTemplate": f"{ROOMS_URI}/{{slug}}/{kind}", "mimeType": mime}
            for kind, mime in RESOURCES.items()
        ]}
    if method == "resources/read":
        if not isinstance(params.get("uri"), str):
            raise RPCError(-32602, "Expected a resource URI")
        return read_resource(client, params["uri"])
    raise RPCError(-32601, "Method not found")


def error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def respond(client, line):
    try:
        request = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return error(None, -32700, "Parse error")
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
            or type(request.get("id")) not in (str, int, type(None))):
        return error(None, -32600, "Invalid request")
    if "id" not in request:
        # Notifications, including initialized and cancelled, never get a reply.
        return None
    request_id = request["id"]
    try:
        params = request.get("params", {})
        if not isinstance(params, dict):
            raise RPCError(-32602, "Expected a params object")
        result = dispatch(client, request["method"], params)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    except RPCError as exc:
        return error(request_id, exc.code, str(exc))
    except (TypeError, ValueError) as exc:
        return error(request_id, -32602, str(exc))
    except ClientError as exc:
        return error(request_id, -32000, str(exc))
    except Exception as exc:
        print(f"MCP request failed: {exc!r}", file=sys.stderr)
        return error(request_id, -32603, "Internal error")


def main(client=None):
    configure_stdio()
    output = sys.stdout.buffer
    with redirect_stdout(sys.stderr):
        client = client or Client()
        for line in sys.stdin.buffer:
            response = respond(client, line)
            if response is None:
                continue
            try:
                frame = encode(response).encode("utf-8")
            except (UnicodeError, ValueError, RecursionError):
                frame = encode(error(None, -32600, "Invalid JSON value")).encode("utf-8")
            try:
                output.write(frame + b"\n")
                output.flush()
            except BrokenPipeError:
                break
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Zero-dependency pure-stdlib JSON-RPC 2.0 MCP stdio server."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import inspect
import json
import sys
from types import SimpleNamespace, UnionType
from typing import Any, Callable, TextIO, Union, get_args, get_origin, get_type_hints

from . import __version__

SUPPORTED_PROTOCOLS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})


@dataclass
class ToolAnnotations:
    readOnlyHint: bool = True
    destructiveHint: bool = False
    idempotentHint: bool = True
    openWorldHint: bool = False


@dataclass
class ToolDef:
    name: str
    description: str
    inputSchema: dict[str, Any]
    annotations: ToolAnnotations
    fn: Callable[..., Any]


def _annotation_to_json_schema(ann: Any) -> dict[str, Any]:
    if ann is inspect.Parameter.empty or ann is Any:
        return {}
    origin = get_origin(ann)
    if origin in (Union, UnionType):
        non_none = [a for a in get_args(ann) if a is not type(None)]
        if len(non_none) == 1:
            return _annotation_to_json_schema(non_none[0])
        return {}
    if origin in (list, set, tuple):
        args = get_args(ann)
        item_schema = _annotation_to_json_schema(args[0]) if args else {"type": "string"}
        return {"type": "array", "items": item_schema or {"type": "string"}}
    if origin is dict:
        return {"type": "object"}
    if ann is bool:
        return {"type": "boolean"}
    if ann is int:
        return {"type": "integer"}
    if ann is float:
        return {"type": "number"}
    if ann is str:
        return {"type": "string"}
    return {}


def _build_input_schema(fn: Callable[..., Any]) -> dict[str, Any]:
    sig = inspect.signature(fn)
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = {}
    properties: dict[str, Any] = {}
    required: list[str] = []
    for pname, param in sig.parameters.items():
        ann = hints.get(pname, param.annotation)
        prop_schema = _annotation_to_json_schema(ann)
        if param.default is not inspect.Parameter.empty and param.default is not None:
            prop_schema["default"] = param.default
        elif param.default is inspect.Parameter.empty:
            required.append(pname)
        properties[pname] = prop_schema
    return {
        "type": "object",
        "properties": properties,
        "required": required,
    }


class StdioMCPServer:
    """Minimal, deterministic JSON-RPC 2.0 MCP server over stdio."""

    def __init__(self, name: str = "ontology-engine", instructions: str = "") -> None:
        self.name = name
        self.instructions = instructions
        self._tools: dict[str, ToolDef] = {}

    def tool(
        self,
        name: str | None = None,
        description: str | None = None,
        annotations: ToolAnnotations | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            tname = name or fn.__name__
            tdesc = description or (fn.__doc__ or "").strip()
            tann = annotations or ToolAnnotations()
            schema = _build_input_schema(fn)
            self._tools[tname] = ToolDef(
                name=tname,
                description=tdesc,
                inputSchema=schema,
                annotations=tann,
                fn=fn,
            )
            return fn

        return decorator

    async def list_tools(self) -> list[ToolDef]:
        return list(self._tools.values())

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> tuple[list[SimpleNamespace], dict[str, Any]]:
        if name not in self._tools:
            raise ValueError(f"Unknown tool: {name}")
        tdef = self._tools[name]
        res = tdef.fn(**(arguments or {}))
        block = SimpleNamespace(type="text", text=json.dumps(res, ensure_ascii=False, default=str))
        return [block], res

    def handle_jsonrpc_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request."},
            }

        # Notifications carry no 'id' field and expect no response frame
        if "id" not in msg:
            return None

        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Request params must be a JSON object."},
            }

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "")
            proto = client_proto if client_proto in SUPPORTED_PROTOCOLS else "2025-03-26"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": self.name, "version": __version__},
                    "instructions": self.instructions,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            tools_payload = [
                {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": t.inputSchema,
                    "annotations": asdict(t.annotations),
                }
                for t in self._tools.values()
            ]
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools_payload}}

        if method == "tools/call":
            tname = params.get("name")
            args = params.get("arguments") or {}
            if not isinstance(tname, str) or tname not in self._tools:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {tname!r}"},
                }
            if not isinstance(args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Tool arguments must be an object."},
                }
            try:
                res = self._tools[tname].fn(**args)
            except TypeError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Invalid tool arguments: {exc}"},
                }
            except (ValueError, RuntimeError, FileNotFoundError) as exc:
                err_payload = {"ok": False, "error": str(exc)}
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
                        "isError": True,
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, default=str)}],
                    "structuredContent": res,
                    "isError": False,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method!r}"},
        }

    def run(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                out_stream.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                out_stream.flush()
                continue

            resp = self.handle_jsonrpc_message(msg)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False, default=str) + "\n")
                out_stream.flush()

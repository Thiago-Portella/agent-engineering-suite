#!/usr/bin/env python3
# Role: controller
"""Servidor MCP Stdio nativo usando SDK oficial mcp (quando ativo) com fallback JSON-RPC 2.0."""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

SRC_DIR = Path(__file__).resolve().parents[2]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from suite import PLUGIN_NAME, SUITE_VERSION
from suite.services.presence_service import PresenceCoordService
from suite.services.runtime_env_service import get_suite_status, run_manual_or_scheduled_update
from suite.services.telemetry_service import (
    telemetry_migrate,
    telemetry_register_plugin,
    telemetry_scan,
    telemetry_verify,
)
from suite.services.verification_service import check_file_gates, run_incremental_mutation_check

TOOLS_CATALOG: list[dict[str, Any]] = [
    {
        "name": "suite_status",
        "description": "Retorna versão, estado de $PLUGIN_DATA/.venv, pacotes ativos e status do auto-updater Git.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "suite_update",
        "description": "Executa verificação de atualização via Git e sincroniza $PLUGIN_DATA/.venv.",
        "inputSchema": {"type": "object", "properties": {"force": {"type": "boolean"}}},
    },
    {
        "name": "presence_status",
        "description": "Lista sessões de agentes ativas/recentes e arquivos tocados no repositório.",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string", "default": "."}, "conv_id": {"type": "string", "default": ""}},
        },
    },
    {
        "name": "check_code_gates",
        "description": "Valida Gate U7 (Role:, <= 250 linhas, nomes) e AST multi-linguagem em um arquivo.",
        "inputSchema": {
            "type": "object",
            "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}, "is_new_file": {"type": "boolean"}},
            "required": ["file_path"],
        },
    },
    {
        "name": "run_mutation_check",
        "description": "Executa mutação AST incremental segura em um módulo Python contra um comando de teste.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_file": {"type": "string"},
                "test_command": {"type": "string"},
                "max_mutants": {"type": "integer", "default": 12},
            },
            "required": ["target_file", "test_command"],
        },
    },
    {
        "name": "telemetry_scan",
        "description": "Inspeciona perfil de software, módulos candidatos e logs .jsonl para telemetria MCP.",
        "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string", "default": "."}}},
    },
    {
        "name": "telemetry_migrate_jsonl",
        "description": "Importa arquivos .jsonl legados para logs/telemetry.db (5 tabelas SQLite WAL).",
        "inputSchema": {
            "type": "object",
            "properties": {"project_dir": {"type": "string", "default": "."}, "purge_legacy": {"type": "boolean", "default": False}},
        },
    },
    {
        "name": "telemetry_verify",
        "description": "Valida inicialização fora da raiz e integridade SQLite de um servidor MCP de telemetria.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string", "default": "."},
                "server_rel": {"type": "string", "default": "mcp/telemetry_server/server.py"},
            },
        },
    },
    {
        "name": "telemetry_register_plugin",
        "description": "Registra com proteção anti-traversal um servidor MCP de telemetria local como plugin.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "display_name": {"type": "string"},
                "server_path": {"type": "string"},
                "description": {"type": "string", "default": ""},
            },
            "required": ["name", "display_name", "server_path"],
        },
    },
]


def dispatch_mcp_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Roteia chamadas de ferramentas MCP para os serviços correspondentes."""
    if name == "suite_status":
        return get_suite_status()
    if name == "suite_update":
        return run_manual_or_scheduled_update(force=bool(args.get("force", False)))
    if name == "presence_status":
        return PresenceCoordService().get_workspace_status(
            str(args.get("workspace", ".")), str(args.get("conv_id", ""))
        )
    if name == "check_code_gates":
        return check_file_gates(str(args["file_path"]), content=args.get("content"), is_new_file=args.get("is_new_file"))
    if name == "run_mutation_check":
        return run_incremental_mutation_check(
            str(args["target_file"]), str(args["test_command"]), max_mutants=int(args.get("max_mutants", 12))
        )
    if name == "telemetry_scan":
        return telemetry_scan(str(args.get("project_dir", ".")))
    if name == "telemetry_migrate_jsonl":
        return telemetry_migrate(str(args.get("project_dir", ".")), bool(args.get("purge_legacy", False)))
    if name == "telemetry_verify":
        return telemetry_verify(str(args.get("project_dir", ".")), str(args.get("server_rel", "mcp/telemetry_server/server.py")))
    if name == "telemetry_register_plugin":
        return telemetry_register_plugin(
            str(args["name"]), str(args["display_name"]), str(args["server_path"]), str(args.get("description", ""))
        )
    raise ValueError(f"Ferramenta desconhecida: {name}")


def handle_jsonrpc_request(req: dict[str, Any]) -> dict[str, Any] | None:
    """Processa uma requisição JSON-RPC 2.0 MCP (usada em testes diretos e fallback stdio)."""
    method = str(req.get("method") or "")
    msg_id = req.get("id")
    params = req.get("params") or {}
    if method.startswith("notifications/"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "initialize":
        proto = str(params.get("protocolVersion") or "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"protocolVersion": proto, "capabilities": {"tools": {}}, "serverInfo": {"name": PLUGIN_NAME, "version": SUITE_VERSION}},
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS_CATALOG}}
    if method == "tools/call":
        try:
            payload = dispatch_mcp_tool(str(params.get("name") or ""), params.get("arguments") or {})
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}], "isError": True},
            }
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


async def _serve_with_official_mcp_sdk() -> None:
    from mcp import stdio_server, types
    from mcp.server import Server

    async def _on_list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        tools = [types.Tool(name=t["name"], description=t["description"], inputSchema=t["inputSchema"]) for t in TOOLS_CATALOG]
        return types.ListToolsResult(tools=tools)

    async def _on_call_tool(_ctx: Any, params: Any) -> types.CallToolResult:
        t_name = getattr(params, "name", "")
        t_args = getattr(params, "arguments", None) or {}
        payload = dispatch_mcp_tool(str(t_name), dict(t_args))
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))],
            isError=False,
        )

    init_kwargs: dict[str, Any] = {"version": SUITE_VERSION}
    if "on_list_tools" in Server.__init__.__code__.co_varnames:
        srv = Server(PLUGIN_NAME, on_list_tools=_on_list_tools, on_call_tool=_on_call_tool, **init_kwargs)
    else:
        srv = Server(PLUGIN_NAME)
        srv.list_tools()(lambda: [types.Tool(name=t["name"], description=t["description"], inputSchema=t["inputSchema"]) for t in TOOLS_CATALOG])
        srv.call_tool()(lambda name, arguments: [types.TextContent(type="text", text=json.dumps(dispatch_mcp_tool(name, arguments or {}), ensure_ascii=False, indent=2))])

    async with stdio_server() as (read_stream, write_stream):
        opts = srv.create_initialization_options() if hasattr(srv, "create_initialization_options") else None
        if opts is not None:
            await srv.run(read_stream, write_stream, opts)
        else:
            await srv.run(read_stream, write_stream)


def _serve_fallback_stdio() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError as exc:
            sys.stderr.write(f"[mcp_server] Linha JSON-RPC inválida ignorada: {exc}\n")
            continue
        resp = handle_jsonrpc_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    force_fallback = bool(argv and "--fallback-jsonrpc" in argv)
    if not force_fallback and importlib.util.find_spec("mcp.server") is not None:
        asyncio.run(_serve_with_official_mcp_sdk())
        return 0
    return _serve_fallback_stdio()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

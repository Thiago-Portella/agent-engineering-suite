#!/usr/bin/env python3
# Role: controller
"""Servidor MCP Stdio nativo usando SDK oficial mcp (quando ativo) com fallback JSON-RPC 2.0."""

import asyncio
import importlib.util
import inspect
import json
import sys
from pathlib import Path
from typing import Any

SRC_DIR = Path(__file__).resolve().parents[2]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from suite import PLUGIN_NAME, SUITE_VERSION
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.services.hook_ipc_service import start_mcp_hook_ipc_server, stop_mcp_hook_ipc_server
from suite.services.presence_service import PresenceCoordService
from suite.services.project_db_service import dispatch_project_tool
from suite.services.review_certification_service import (
    get_tree_gate_status,
    run_incremental_mutation_check,
    submit_review_verdict,
    verify_workspace_suite,
)
from suite.services.runtime_env_service import get_suite_status, run_manual_or_scheduled_update
from suite.services.task_workspace_service import tasks_complete, tasks_ready, tasks_status, tmp_clean
from suite.services.telemetry_service import (
    telemetry_migrate,
    telemetry_register_plugin,
    telemetry_scan,
    telemetry_verify,
)
from suite.services.verification_service import check_file_gates, normalize_and_contain_gate_target
from suite.services.workspace_doctor_service import session_bundle, workspace_doctor


_MUTATING_CHECKPOINT_ACTIONS = frozenset({"save", "rewind", "delete", "worktree_ensure", "worktree", "worktree_remove"})


def _resolve_mcp_workspace(
    tool_name: str,
    args: dict[str, Any],
    *,
    key: str = "workspace",
    mutating: bool = False,
) -> str:
    """Saneia workspace=None e bloqueia fail-closed acesso MCP acidental em $PLUGIN_ROOT."""
    raw_val = args.get(key)
    raw = "" if raw_val is None else str(raw_val).strip()
    norm_raw = raw.replace("\\", "/")
    is_dot = not raw or (not Path(norm_raw).is_absolute() and Path(norm_raw).as_posix() == ".")
    if is_dot:
        cwd_res = Path.cwd().resolve()
        plugin_root_res = Path(__file__).resolve().parents[3]
        if cwd_res.is_relative_to(plugin_root_res):
            if mutating:
                raise ValueError(
                    f"Ferramenta MCP mutável '{tool_name}' exige '{key}' explícito (caminho absoluto do projeto alvo); "
                    f"default '.' apontaria para o diretório do plugin ('{plugin_root_res}') e quebraria o auto-updater."
                )
            raise ValueError(
                f"Ferramenta MCP '{tool_name}' exige '{key}' explícito (caminho absoluto do projeto alvo); "
                f"default '.' apontaria para o diretório do plugin ('{plugin_root_res}') e vazaria contexto do próprio plugin."
            )
    return raw or "."


def dispatch_code_intel(args: dict[str, Any]) -> dict[str, Any]:
    """Despacha argumentos unificados de code_intel (MCP e CLI) para code_intel_service."""
    from suite.services.code_intel_service import run_code_intel

    raw_ws = args.get("workspace")
    workspace = "." if raw_ws is None else (str(raw_ws).strip() or ".")
    mode_raw = "repo_map" if args.get("mode") is None else str(args["mode"]).replace("-", "_")
    symbol = "" if args.get("symbol") is None else str(args["symbol"])
    file_path = "" if args.get("file_path") is None else str(args["file_path"]).strip()
    focus = list(args["focus_paths"]) if isinstance(args.get("focus_paths"), list) else args.get("focus_paths")
    max_lines = 120 if args.get("max_lines") is None else args["max_lines"]
    max_refs = 50 if args.get("max_refs") is None else args["max_refs"]
    return run_code_intel(
        workspace,
        mode=mode_raw,
        focus_paths=focus,
        symbol=symbol,
        max_lines=max_lines,
        file_path=file_path,
        max_refs=max_refs,
    )


def _dispatch_check_code_gates(args: dict[str, Any]) -> dict[str, Any]:
    """Despacha check_code_gates com isolamento de workspace, normalização e bloqueio de path traversal."""
    raw_fp_val = args.get("file_path")
    if not isinstance(raw_fp_val, str) or not raw_fp_val.strip() or "\x00" in raw_fp_val:
        raise ValueError("Caminho inválido para check_code_gates.")
    raw_fp = raw_fp_val.strip()
    raw_ws = args.get("workspace")
    ws_given = raw_ws is not None and bool(str(raw_ws).strip())
    ws = _resolve_mcp_workspace("check_code_gates", args, mutating=False) if (ws_given or not Path(raw_fp).is_absolute()) else None
    target = normalize_and_contain_gate_target(raw_fp, workspace=ws)
    return check_file_gates(target, content=args.get("content"), is_new_file=args.get("is_new_file"), workspace=ws)


def dispatch_mcp_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Roteia chamadas de ferramentas MCP para os serviços correspondentes."""
    if name.startswith("project_"):
        ws = _resolve_mcp_workspace(name, args, mutating=(name != "project_query"))
        return dispatch_project_tool(name, {**args, "workspace": ws})
    if name == "suite_status":
        return get_suite_status()
    if name == "suite_update":
        return run_manual_or_scheduled_update(force=bool(args.get("force", False)))
    if name == "presence_status":
        ws = _resolve_mcp_workspace(name, args, mutating=False)
        conv_id = "" if args.get("conv_id") is None else str(args.get("conv_id"))
        return PresenceCoordService().get_workspace_status(ws, conv_id)
    if name == "check_code_gates":
        return _dispatch_check_code_gates(args)
    if name == "verify_full_suite":
        ws = _resolve_mcp_workspace(name, args, mutating=True)
        return verify_workspace_suite(ws, str(args.get("conv_id") or "default"))
    if name == "record_review_verdict":
        ws = _resolve_mcp_workspace(name, args, mutating=True)
        conv_id = "" if args.get("conv_id") is None else str(args.get("conv_id"))
        return submit_review_verdict(
            ws,
            conv_id,
            str(args["reviewer_role"]),
            str(args["verdict"]),
            str(args.get("summary", "")),
            spec_id=args.get("spec_id"),
            evidence=args.get("evidence"),
            gaps=args.get("gaps"),
            verifications=args.get("verifications"),
        )
    if name == "gate_status":
        ws = _resolve_mcp_workspace(name, args, mutating=False)
        return get_tree_gate_status(ws, str(args.get("conv_id") or "default"))
    if name == "run_mutation_check":
        resolved_ws = _resolve_mcp_workspace(name, args, mutating=False)
        mut_kwargs: dict[str, Any] = {"max_mutants": int(args.get("max_mutants", 12))}
        sig_params = inspect.signature(run_incremental_mutation_check).parameters
        if "fast" in sig_params:
            mut_kwargs["fast"] = bool(args.get("fast", False))
        if "workspace" in sig_params:
            raw_ws = args.get("workspace")
            mut_kwargs["workspace"] = resolved_ws if (raw_ws is not None and str(raw_ws).strip()) else ""
        return run_incremental_mutation_check(str(args["target_file"]), str(args["test_command"]), **mut_kwargs)
    if name == "telemetry_scan":
        return telemetry_scan(_resolve_mcp_workspace(name, args, key="project_dir", mutating=False))
    if name == "telemetry_migrate_jsonl":
        pdir = _resolve_mcp_workspace(name, args, key="project_dir", mutating=True)
        return telemetry_migrate(pdir, bool(args.get("purge_legacy", False)))
    if name == "telemetry_verify":
        pdir = _resolve_mcp_workspace(name, args, key="project_dir", mutating=False)
        return telemetry_verify(pdir, str(args.get("server_rel", "mcp/telemetry_server/server.py")))
    if name == "telemetry_register_plugin":
        return telemetry_register_plugin(str(args["name"]), str(args["display_name"]), str(args["server_path"]), str(args.get("description", "")))
    if name == "tasks_status":
        ws = _resolve_mcp_workspace(name, args, mutating=(args.get("save_tasks") is not None))
        return tasks_status(ws, str(args["feature"]), save_tasks=args.get("save_tasks"))
    if name == "tasks_ready":
        ws = _resolve_mcp_workspace(name, args, mutating=False)
        return tasks_ready(ws, str(args["feature"]), max_parallel=int(args.get("max_parallel", 4)))
    if name == "tasks_complete":
        ws = _resolve_mcp_workspace(name, args, mutating=True)
        return tasks_complete(
            ws,
            str(args["feature"]),
            str(args["subtask_id"]),
            str(args.get("summary", "")),
            agent_id=args.get("agent_id"),
        )
    if name == "tmp_clean":
        dry_run = bool(args.get("dry_run", False))
        ws = _resolve_mcp_workspace(name, args, mutating=(not dry_run))
        return tmp_clean(
            ws,
            external_days=int(args.get("external_days", 7)),
            task_days=int(args.get("task_days", 30)),
            dry_run=dry_run,
            session_days=int(args.get("session_days", 7)),
        )
    if name == "workspace_doctor":
        return workspace_doctor(_resolve_mcp_workspace(name, args, mutating=False))
    if name == "session_bundle":
        action = str(args["action"])
        ws = _resolve_mcp_workspace(name, args, mutating=(action.strip().lower() != "read"))
        return session_bundle(
            ws,
            action,
            str(args["session_id"]),
            goal=str(args.get("goal", "")),
            mode=str(args.get("mode", "light")),
            phase=args.get("phase"),
            files=args.get("files"),
            note=args.get("note"),
            status=args.get("status"),
            summary=args.get("summary"),
        )
    if name == "code_intel":
        ws = _resolve_mcp_workspace(name, args, mutating=False)
        return dispatch_code_intel({**args, "workspace": ws})
    if name == "workspace_checkpoint":
        from suite.services.checkpoint_service import dispatch_checkpoint_tool
        action = str(args.get("action") or "").strip().lower()
        ws = _resolve_mcp_workspace(name, args, mutating=(action in _MUTATING_CHECKPOINT_ACTIONS))
        return dispatch_checkpoint_tool({**args, "workspace": ws})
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
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"protocolVersion": proto, "capabilities": {"tools": {}}, "serverInfo": {"name": PLUGIN_NAME, "version": SUITE_VERSION}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": list(TOOLS_CATALOG)}}
    if method == "tools/call":
        try:
            payload = dispatch_mcp_tool(str(params.get("name") or ""), params.get("arguments") or {})
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}], "isError": True}}
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


async def _serve_with_official_mcp_sdk() -> None:
    from mcp import stdio_server, types
    from mcp.server import Server

    async def _on_list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[types.Tool(name=t["name"], description=t["description"], inputSchema=t["inputSchema"]) for t in TOOLS_CATALOG])

    async def _on_call_tool(_ctx: Any, params: Any) -> types.CallToolResult:
        try:
            payload = dispatch_mcp_tool(str(getattr(params, "name", "")), dict(getattr(params, "arguments", None) or {}))
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))],
                isError=False,
            )
        except (ValueError, TypeError, OverflowError, FileNotFoundError, KeyError, OSError) as exc:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))],
                isError=True,
            )

    sig_params = inspect.signature(Server.__init__).parameters
    if "on_list_tools" in sig_params:
        srv = Server(PLUGIN_NAME, on_list_tools=_on_list_tools, on_call_tool=_on_call_tool, version=SUITE_VERSION)
    else:
        srv = Server(PLUGIN_NAME)
        srv.list_tools()(lambda: [types.Tool(name=t["name"], description=t["description"], inputSchema=t["inputSchema"]) for t in TOOLS_CATALOG])

        def _legacy_call_tool(name: str, arguments: dict[str, Any] | None) -> list[Any]:
            try:
                payload = dispatch_mcp_tool(name, arguments or {})
                return [types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))]
            except (ValueError, TypeError, OverflowError, FileNotFoundError, KeyError, OSError) as exc:
                return [types.TextContent(type="text", text=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))]

        srv.call_tool()(_legacy_call_tool)

    async with stdio_server() as (read_stream, write_stream):
        opts = srv.create_initialization_options() if hasattr(srv, "create_initialization_options") else None
        await (srv.run(read_stream, write_stream, opts) if opts is not None else srv.run(read_stream, write_stream))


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
    ipc_srv: Any = None
    try:
        ipc_srv = start_mcp_hook_ipc_server()
    except OSError as exc:
        sys.stderr.write(f"[mcp_server] Listener IPC de hooks indisponível: {exc}\n")
    try:
        if not (argv and "--fallback-jsonrpc" in argv) and importlib.util.find_spec("mcp.server") is not None:
            asyncio.run(_serve_with_official_mcp_sdk())
            return 0
        return _serve_fallback_stdio()
    finally:
        if ipc_srv is not None:
            stop_mcp_hook_ipc_server(ipc_srv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

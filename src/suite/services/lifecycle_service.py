# Role: service
"""Serviço unificado de ciclo de vida que funde Presence Mesh, Zero-Bug Gates e Auto-Update."""

from typing import Any

from suite.adapters.gate_telemetry_adapter import read_top_knowledge_notes, record_gate_telemetry_hit
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import canonicalize_fs_path, resolve_repo_root
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.gate_telemetry_policy import classify_gate_block
from suite.policies.memory_notes_policy import select_and_format_session_notes
from suite.policies.path_identity_policy import is_canonical_subpath
from suite.services.presence_service import PresenceCoordService
from suite.services.runtime_env_service import on_session_start_background_maintenance
from suite.services.session_lifecycle_service import (
    enforce_pre_tool_orchestrator_mcp_guard,
    evaluate_mvi_stop_guard,
    finalize_approved_stop_session,
    record_approved_pre_tool_activity,
    record_post_tool_session_activity,
    record_session_start_identity,
)
from suite.services.verification_service import (
    evaluate_stop_gate,
    on_pre_invocation_gate,
    process_post_tool_gate,
    process_pre_tool_gate,
)
from suite.services.workspace_doctor_service import build_session_start_workspace_hint


def _extract_post_tool_meta(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    if not tool_call and isinstance(payload.get("tool_call"), dict):
        tool_call = payload["tool_call"]
    tool_name = str(
        tool_call.get("name")
        or payload.get("tool_name")
        or payload.get("toolName")
        or payload.get("tool")
        or ""
    ).strip().lower()
    raw_args = tool_call.get("args")
    if not isinstance(raw_args, dict):
        raw_args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    return tool_name, raw_args


def _resolve_telemetry_workspaces(payload: dict[str, Any]) -> list[str]:
    """Resolve workspaces candidatos isolando estritamente o repositório do file_path quando informado."""
    workspaces = [str(w).strip() for w in (payload.get("workspacePaths") or []) if w and str(w).strip()]
    _, tool_args = _extract_post_tool_meta(payload)
    file_path = str(
        tool_args.get("Path")
        or tool_args.get("TargetFile")
        or tool_args.get("file_path")
        or tool_args.get("path")
        or ""
    ).strip()

    if file_path:
        target_canon = canonicalize_fs_path(file_path)
        matched_ws = [
            (len(ws_canon), ws)
            for ws in workspaces
            if (ws_canon := canonicalize_fs_path(ws)) and is_canonical_subpath(target_canon, ws_canon)
        ]
        if matched_ws:
            matched_ws.sort(key=lambda item: item[0], reverse=True)
            return [matched_ws[0][1]]
        repo_root, ws_canon = resolve_repo_root([file_path])
        explicit_repo = repo_root or ws_canon
        if explicit_repo:
            return [explicit_repo]

    ordered: list[str] = []
    seen_canon: set[str] = set()
    for ws in workspaces:
        canon = canonicalize_fs_path(ws)
        if canon and canon not in seen_canon:
            seen_canon.add(canon)
            ordered.append(ws)
    return ordered


def _record_hook_block(payload: dict[str, Any], gate_stage: str, result: dict[str, Any]) -> None:
    candidates = _resolve_telemetry_workspaces(payload)
    if not candidates:
        return
    reason = str(result.get("reason") or result.get("message") or "")
    stage, rule_code, outcome = classify_gate_block(gate_stage, reason, outcome="blocked")
    for ws in candidates:
        if record_gate_telemetry_hit(ws, stage, rule_code, outcome):
            return


def _format_session_start_notes(workspace_paths: list[Any]) -> str:
    for raw_ws in workspace_paths:
        ws = str(raw_ws or "").strip()
        if not ws:
            continue
        notes = read_top_knowledge_notes(ws)
        block = select_and_format_session_notes(notes)
        if block:
            return block
    return ""


def dispatch_hook_event(event_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Executa em processo único todos os subsistemas correspondentes ao evento do hook."""
    ev = (event_name or "").strip().lower()
    if ev == "post-tool":
        tool_name, tool_args = _extract_post_tool_meta(payload)
        if tool_name not in {"run_command", "invoke_subagent"}:
            return {}
        if tool_name == "run_command":
            cmd_line = str(tool_args.get("CommandLine") or tool_args.get("command") or "")
            if is_safe_readonly_command(cmd_line):
                return {}

    store = PresenceStoreAdapter()
    presence = PresenceCoordService(store=store)

    if ev == "session-start":
        on_session_start_background_maintenance()
        res = presence.on_session_or_invocation(payload, "session-start")
        record_session_start_identity(payload, store=store)
        workspaces = payload.get("workspacePaths") or []
        hint = build_session_start_workspace_hint(workspaces)
        if hint:
            existing_msg = str(res.get("systemMessage", ""))
            res["systemMessage"] = f"{existing_msg}\n{hint}" if existing_msg else hint
        notes_block = _format_session_start_notes(workspaces)
        if notes_block:
            existing_ctx = str(res.get("additionalContext") or "")
            res["additionalContext"] = f"{existing_ctx}\n\n{notes_block}" if existing_ctx else notes_block
        return res

    if ev == "pre-invocation":
        on_pre_invocation_gate(payload, store=store)
        return presence.on_session_or_invocation(payload, "pre-invocation")

    if ev == "pre-tool":
        pres_res = presence.on_pre_tool_use(payload)
        if pres_res.get("decision") == "deny":
            _record_hook_block(payload, "pre_tool", pres_res)
            return pres_res
        mcp_res = enforce_pre_tool_orchestrator_mcp_guard(payload, store=store)
        if mcp_res.get("decision") == "deny":
            _record_hook_block(payload, "pre_tool", mcp_res)
            return mcp_res
        gate_res = process_pre_tool_gate(payload, store=store)
        if gate_res.get("decision") == "deny":
            _record_hook_block(payload, "pre_tool", gate_res)
            return gate_res
        record_approved_pre_tool_activity(payload, store=store)
        return gate_res

    if ev == "post-tool":
        presence.on_post_tool_use(payload)
        touched_signal: list[bool] = []
        res = process_post_tool_gate(payload, store=store, touched_signal=touched_signal)
        record_post_tool_session_activity(payload, store=store, touched_changed=bool(touched_signal and touched_signal[0]))
        return res

    if ev == "stop":
        ver_res = evaluate_stop_gate(payload, store=store)
        if ver_res.get("decision") == "continue":
            _record_hook_block(payload, "stop", ver_res)
            return ver_res
        mvi_res = evaluate_mvi_stop_guard(payload, store=store)
        if mvi_res.get("decision") == "continue":
            _record_hook_block(payload, "stop", mvi_res)
            return mvi_res
        final_res = presence.on_stop(payload)
        if final_res.get("decision") == "continue":
            _record_hook_block(payload, "stop", final_res)
        return finalize_approved_stop_session(payload, final_res, store=store)

    return {"decision": "allow"}

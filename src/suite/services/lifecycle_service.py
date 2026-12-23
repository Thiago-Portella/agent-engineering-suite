# Role: service
"""Serviço unificado de ciclo de vida que funde Presence Mesh, Zero-Bug Gates e Auto-Update."""

import time
from contextlib import closing
from typing import Any

from suite.adapters.gate_telemetry_adapter import read_top_knowledge_notes, record_gate_telemetry_hit
from suite.adapters.presence_store_adapter import ACTIVE_HEARTBEAT_TTL_SECONDS, SUBAGENT_GRACE_SECONDS, PresenceStoreAdapter
from suite.adapters.repo_root_adapter import canonicalize_fs_path, resolve_repo_root
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.agent_gate_policy import (
    is_background_workflow_launch,
    is_safe_readonly_command,
    is_smoke_probe_command,
)
from suite.policies.gate_telemetry_policy import classify_gate_block
from suite.policies.hook_response_policy import merge_inject_steps, sanitize_hook_response
from suite.policies.memory_notes_policy import select_and_format_session_notes
from suite.policies.orchestrator_guard_policy import extract_mcp_server_and_tool
from suite.policies.path_identity_policy import is_canonical_subpath
from suite.services.checkpoint_service import ensure_session_auto_checkpoint
from suite.services.jit_memory_service import (
    attach_pre_tool_jit_notes,
    build_pre_tool_jit_response,
    drain_pre_invocation_jit_blocks,
)
from suite.services.presence_service import PresenceCoordService
from suite.services.project_gate_service import read_project_spec_status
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
    tool_name = str(tool_call.get("name") or payload.get("tool_name") or payload.get("toolName") or payload.get("tool") or "").strip().lower()
    raw_args = tool_call.get("args")
    if not isinstance(raw_args, dict):
        raw_args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    return tool_name, raw_args


def _resolve_telemetry_workspaces(payload: dict[str, Any]) -> list[str]:
    """Resolve workspaces candidatos isolando estritamente o repositório do file_path quando informado."""
    workspaces = [str(w).strip() for w in (payload.get("workspacePaths") or []) if w and str(w).strip()]
    _, tool_args = _extract_post_tool_meta(payload)
    file_path = str(tool_args.get("Path") or tool_args.get("TargetFile") or tool_args.get("file_path") or tool_args.get("path") or "").strip()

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


_SPEC_BINDING_TOOLS = frozenset({"project_upsert_spec", "project_upsert_criterion", "project_upsert_gap", "record_review_verdict"})


def _spec_allowed_for_active_binding(payload: dict[str, Any], eff_args: dict[str, Any], spec_id: str) -> bool:
    """Retorna True se spec_id está 'active' no banco do projeto (ou se não há .agents/project.db)."""
    raw_ws = str(eff_args.get("workspace") or "").strip()
    candidates = ([raw_ws] if raw_ws else []) + _resolve_telemetry_workspaces(payload)
    saw_store = False
    for ws in candidates:
        has_store, status = read_project_spec_status(ws, spec_id)
        if has_store:
            saw_store = True
            if status == "active":
                return True
    return not saw_store


def _capture_active_spec_from_pre_tool(payload: dict[str, Any], store: PresenceStoreAdapter) -> None:
    """Auto-vincula ou limpa active_spec_id na árvore da sessão quando uma ferramenta de spec/revisão é aprovada."""
    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return
    tool_name, raw_args = _extract_post_tool_meta(payload)
    target_tool, eff_args = tool_name, raw_args
    if tool_name == "call_mcp_tool" or tool_name.startswith("mcp_"):
        extracted = extract_mcp_server_and_tool(tool_name, raw_args)
        if extracted is None:
            return
        target_tool = extracted[1].strip().lower()
        if tool_name == "call_mcp_tool":
            nested = raw_args.get("Arguments") if isinstance(raw_args.get("Arguments"), dict) else raw_args.get("arguments")
            eff_args = nested if isinstance(nested, dict) else {}
    if target_tool not in _SPEC_BINDING_TOOLS:
        return
    raw_spec = eff_args.get("spec_id") or (eff_args.get("id") if target_tool == "project_upsert_spec" else "")
    spec_id = str(raw_spec or "").strip()
    if not spec_id or spec_id.lower() == "general":
        return
    vstore = VerificationStoreAdapter(store)
    if target_tool == "project_upsert_spec":
        raw_status = str(eff_args.get("status") or "").strip().lower()
        if raw_status in {"completed", "archived"}:
            root_id, _ = store.get_session_identity(conv_id)
            tree_root = root_id or conv_id
            if str(vstore.get_tree_state(tree_root).get("active_spec_id") or "").strip() == spec_id:
                vstore.set_active_spec(tree_root, "")
            return
        if raw_status and raw_status != "active":
            return
        if not raw_status and not _spec_allowed_for_active_binding(payload, eff_args, spec_id):
            return
    elif target_tool in {"project_upsert_criterion", "project_upsert_gap"}:
        if not _spec_allowed_for_active_binding(payload, eff_args, spec_id):
            return
    vstore.set_active_spec(conv_id, spec_id)


def _disarm_parent_async_wait_if_no_active_children(
    payload: dict[str, Any], store: PresenceStoreAdapter, *, allow_root: bool = False
) -> None:
    """Desarma async_wait da raiz quando não restam filhos ativos nem spawns pendentes na árvore."""
    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "").strip()
    if not conv_id:
        return
    root_id, _ = store.get_session_identity(conv_id)
    if not root_id or (not allow_root and conv_id == root_id):
        return
    now_ts, excl = time.time(), ("" if allow_root else conv_id)
    with closing(store.connect()) as conn:
        other_active = conn.execute(
            "SELECT 1 FROM agent_sessions WHERE root_session_id = ? AND conversation_id != ? "
            "AND conversation_id != ? AND status = 'ACTIVE' AND last_heartbeat_at >= ? LIMIT 1",
            (root_id, root_id, excl, now_ts - ACTIVE_HEARTBEAT_TTL_SECONDS),
        ).fetchone()
        pending_spawn = (
            conn.execute(
                "SELECT 1 FROM subagent_spawns WHERE (parent_id = ? OR root_session_id = ?) "
                "AND remaining_slots > 0 AND spawned_at >= ? LIMIT 1",
                (root_id, root_id, now_ts - SUBAGENT_GRACE_SECONDS),
            ).fetchone()
            if other_active is None
            else None
        )
    if other_active is None and pending_spawn is None:
        VerificationStoreAdapter(store).set_async_wait(root_id, armed=False)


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
    post_tool_name = ""
    if ev == "post-tool":
        post_tool_name, tool_args = _extract_post_tool_meta(payload)
        if post_tool_name not in {"run_command", "invoke_subagent", "run_workflow", "swarm"}:
            return {}
        if post_tool_name == "run_command":
            cmd_line = str(tool_args.get("CommandLine") or tool_args.get("command") or "")
            if not is_smoke_probe_command(cmd_line) and is_safe_readonly_command(cmd_line):
                return {}

    if ev == "pre-tool" and _extract_post_tool_meta(payload)[0] == "read_file":
        return sanitize_hook_response(ev, build_pre_tool_jit_response(payload))
    store = PresenceStoreAdapter()
    presence = PresenceCoordService(store=store)

    if ev == "session-start":
        on_session_start_background_maintenance()
        res = presence.on_session_or_invocation(payload, "session-start")
        record_session_start_identity(payload, store=store)
        workspaces = payload.get("workspacePaths") or []
        hint = build_session_start_workspace_hint(workspaces)
        notes_block = _format_session_start_notes(workspaces)
        return sanitize_hook_response(ev, merge_inject_steps(res, hint, notes_block))

    if ev == "pre-invocation":
        on_pre_invocation_gate(payload, store=store)
        res = presence.on_session_or_invocation(payload, "pre-invocation")
        pending_blocks = drain_pre_invocation_jit_blocks(payload, store=store)
        return sanitize_hook_response(ev, merge_inject_steps(res, *pending_blocks))

    if ev == "pre-tool":
        pres_res = presence.on_pre_tool_use(payload)
        if pres_res.get("decision") == "deny":
            _record_hook_block(payload, "pre_tool", pres_res)
            return sanitize_hook_response(ev, pres_res)
        mcp_res = enforce_pre_tool_orchestrator_mcp_guard(payload, store=store)
        if mcp_res.get("decision") == "deny":
            _record_hook_block(payload, "pre_tool", mcp_res)
            return sanitize_hook_response(ev, mcp_res)
        gate_res = process_pre_tool_gate(payload, store=store)
        if gate_res.get("decision") == "deny":
            _record_hook_block(payload, "pre_tool", gate_res)
            return sanitize_hook_response(ev, gate_res)
        ensure_session_auto_checkpoint(payload, store=store)
        record_approved_pre_tool_activity(payload, store=store)
        _capture_active_spec_from_pre_tool(payload, store)
        return sanitize_hook_response(ev, attach_pre_tool_jit_notes(payload, gate_res, store=store))

    if ev == "post-tool":
        post_res = presence.on_post_tool_use(payload)
        if post_tool_name in {"run_workflow", "swarm"}:
            if not post_res.get("background_workflow") and not is_background_workflow_launch(payload):
                _disarm_parent_async_wait_if_no_active_children(payload, store, allow_root=True)
            return sanitize_hook_response(ev, {})
        touched_signal: list[bool] = []
        res = process_post_tool_gate(payload, store=store, touched_signal=touched_signal)
        record_post_tool_session_activity(payload, store=store, touched_changed=bool(touched_signal and touched_signal[0]))
        return sanitize_hook_response(ev, res)

    if ev == "stop":
        ver_res = evaluate_stop_gate(payload, store=store)
        if ver_res.get("decision") == "continue":
            _record_hook_block(payload, "stop", ver_res)
            return sanitize_hook_response(ev, ver_res)
        mvi_res = evaluate_mvi_stop_guard(payload, store=store)
        if mvi_res.get("decision") == "continue":
            _record_hook_block(payload, "stop", mvi_res)
            return sanitize_hook_response(ev, mvi_res)
        final_res = presence.on_stop(payload)
        if final_res.get("decision") == "continue":
            _record_hook_block(payload, "stop", final_res)
        elif final_res.get("decision") == "allow":
            _disarm_parent_async_wait_if_no_active_children(payload, store)
        return sanitize_hook_response(ev, finalize_approved_stop_session(payload, final_res, store=store))

    return sanitize_hook_response(ev, {"decision": "allow"})

# Role: service
"""Serviço unificado de ciclo de vida que funde Presence Mesh, Zero-Bug Gates e Auto-Update."""

from typing import Any

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.policies.agent_gate_policy import is_safe_readonly_command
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
        hint = build_session_start_workspace_hint(payload.get("workspacePaths") or [])
        if hint:
            existing_msg = str(res.get("systemMessage", ""))
            res["systemMessage"] = f"{existing_msg}\n{hint}" if existing_msg else hint
        return res

    if ev == "pre-invocation":
        on_pre_invocation_gate(payload, store=store)
        return presence.on_session_or_invocation(payload, "pre-invocation")

    if ev == "pre-tool":
        pres_res = presence.on_pre_tool_use(payload)
        if pres_res.get("decision") == "deny":
            return pres_res
        mcp_res = enforce_pre_tool_orchestrator_mcp_guard(payload, store=store)
        if mcp_res.get("decision") == "deny":
            return mcp_res
        gate_res = process_pre_tool_gate(payload, store=store)
        if gate_res.get("decision") == "deny":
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
            return ver_res
        mvi_res = evaluate_mvi_stop_guard(payload, store=store)
        if mvi_res.get("decision") == "continue":
            return mvi_res
        final_res = presence.on_stop(payload)
        return finalize_approved_stop_session(payload, final_res, store=store)

    return {"decision": "allow"}

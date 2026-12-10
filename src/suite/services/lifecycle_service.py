# Role: service
"""Serviço unificado de ciclo de vida que funde Presence Mesh, Zero-Bug Gates e Auto-Update."""

from typing import Any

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


def dispatch_hook_event(event_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Executa em processo único todos os subsistemas correspondentes ao evento do hook."""
    ev = (event_name or "").strip().lower()
    presence = PresenceCoordService()

    if ev == "session-start":
        on_session_start_background_maintenance()
        res = presence.on_session_or_invocation(payload, "session-start")
        record_session_start_identity(payload)
        hint = build_session_start_workspace_hint(payload.get("workspacePaths") or [])
        if hint:
            existing_msg = str(res.get("systemMessage", ""))
            res["systemMessage"] = f"{existing_msg}\n{hint}" if existing_msg else hint
        return res

    if ev == "pre-invocation":
        on_pre_invocation_gate(payload)
        return presence.on_session_or_invocation(payload, "pre-invocation")

    if ev == "pre-tool":
        pres_res = presence.on_pre_tool_use(payload)
        if pres_res.get("decision") == "deny":
            return pres_res
        mcp_res = enforce_pre_tool_orchestrator_mcp_guard(payload)
        if mcp_res.get("decision") == "deny":
            return mcp_res
        gate_res = process_pre_tool_gate(payload)
        if gate_res.get("decision") == "deny":
            return gate_res
        record_approved_pre_tool_activity(payload)
        return gate_res

    if ev == "post-tool":
        presence.on_post_tool_use(payload)
        res = process_post_tool_gate(payload)
        record_post_tool_session_activity(payload)
        return res

    if ev == "stop":
        ver_res = evaluate_stop_gate(payload)
        if ver_res.get("decision") == "continue":
            return ver_res
        mvi_res = evaluate_mvi_stop_guard(payload)
        if mvi_res.get("decision") == "continue":
            return mvi_res
        final_res = presence.on_stop(payload)
        return finalize_approved_stop_session(payload, final_res)

    return {"decision": "allow"}

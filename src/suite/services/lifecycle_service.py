# Role: service
"""Serviço unificado de ciclo de vida que funde Presence Mesh, Zero-Bug Gates e Auto-Update."""

from typing import Any

from suite.services.presence_service import PresenceCoordService
from suite.services.runtime_env_service import on_session_start_background_maintenance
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
        return process_pre_tool_gate(payload)

    if ev == "post-tool":
        return process_post_tool_gate(payload)

    if ev == "stop":
        ver_res = evaluate_stop_gate(payload)
        if ver_res.get("decision") == "continue":
            return ver_res
        return presence.on_stop(payload)

    return {"decision": "allow"}

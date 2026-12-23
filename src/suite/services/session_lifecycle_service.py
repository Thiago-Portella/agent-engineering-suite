# Role: service
"""Orquestração do ciclo lazy de sessões, guarda MCP do orchestrator e guardrail único de MVI."""

from typing import Any

from suite.adapters.jit_notes_state_adapter import JitNotesStateAdapter
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root, resolve_touched_repo_root
from suite.adapters.session_runtime_state_adapter import (
    SessionRuntimeStateAdapter, detect_real_project_workspace, has_uncommitted_git_changes,
    is_valid_session_identifier, session_manifest_exists, to_workspace_relative_posix,
)
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.adapters.workspace_session_adapter import has_mvi_context_dir, has_project_db_store, read_session_manifest
from suite.policies.orchestrator_guard_policy import (
    detect_orchestrator_session, evaluate_orchestrator_mcp_access, evaluate_sub_orchestrator_recursion_guard,
    extract_mcp_server_and_tool, format_commit_reminder, has_explicit_orchestrator_identity, should_trigger_mvi_stop_guard,
)
from suite.policies.session_bundle_policy import CLOSED_SESSION_STATUSES, validate_artifact_path, validate_session_id
from suite.services.verification_service import EDIT_TOOLS
from suite.services.workspace_doctor_service import session_bundle

DELEGATION_TOOLS: frozenset[str] = frozenset({"invoke_subagent", "run_workflow"})
_EMPTY_FLAGS: dict[str, bool] = {
    "explicit_orchestrator": False, "has_spawned_subagent": False,
    "has_direct_edit": False, "mvi_guard_prompted": False, "session_manifest_initialized": False,
}
MVI_STOP_GUARD_REASON = (
    "[SUITE STOP GATE — BANCO DE PROJETO AUSENTE (AVISO ÚNICO)]\n"
    "Este repositório Git ainda não possui `.agents/project.db`. "
    "Inicialize `.agents/project.db` via `project_init` / `context-setup` antes de encerrar; na próxima tentativa o encerramento será liberado."
)


def _extract_tool_and_args(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    tool_call = payload.get("toolCall") or {}
    raw_args = tool_call.get("args")
    return str(tool_call.get("name") or "").strip().lower(), (raw_args if isinstance(raw_args, dict) else {})


def _safe_flags_op(op_name: str, root_id: str, fn: Any, default: dict[str, bool]) -> dict[str, bool]:
    try:
        return fn()
    except Exception as exc:
        append_diagnostic_log("session_lifecycle", f"Falha segura em {op_name}('{root_id}'): {exc}")
        return dict(default)


def _safe_lazy_session_touch(
    workspaces: list[str], root_id: str, phase: str, goal: str = "",
    files: list[str] | None = None, subagents: list[str] | None = None, note: str | None = None,
    skip_if_files_present: bool = False,
) -> bool:
    """Inicializa ou atualiza .tmp/sessions/<root_id>/.manifest.json apenas em projetos reais."""
    proj_ws, _ = detect_real_project_workspace(workspaces)
    if not proj_ws or not is_valid_session_identifier(root_id):
        return False
    safe_id = validate_session_id(root_id)

    safe_files: list[str] = []
    for raw_path in files or []:
        rel_posix = to_workspace_relative_posix(proj_ws, raw_path)
        if not rel_posix:
            continue
        try:
            safe_files.append(validate_artifact_path(rel_posix))
        except ValueError as exc:
            append_diagnostic_log("session_lifecycle", f"Artefato ignorado na sessão '{safe_id}': {exc}")

    try:
        if not session_manifest_exists(proj_ws, safe_id):
            session_bundle(proj_ws, "init", safe_id, goal=goal or "Sessão automática", mode="light")
            if phase != "init" or safe_files or subagents or note:
                session_bundle(proj_ws, "update", safe_id, phase=phase, files=safe_files or None, subagents=subagents or None, note=note)
            return True

        current = read_session_manifest(proj_ws, safe_id)
        if str(current.get("status", "")).strip().lower() in CLOSED_SESSION_STATUSES:
            return False
        if skip_if_files_present and set(safe_files).issubset(set(current.get("files") or [])):
            return False
        session_bundle(proj_ws, "update", safe_id, phase=phase, files=safe_files or None, subagents=subagents or None, note=note)
        return True
    except (OSError, ValueError) as exc:
        append_diagnostic_log("session_lifecycle", f"Falha segura ao atualizar sessão '{safe_id}': {exc}")
        return False


def record_session_start_identity(payload: dict[str, Any], store: PresenceStoreAdapter | None = None) -> None:
    """Registra identidade explícita de orchestrator no SessionStart sem tocar no workspace."""
    if not has_explicit_orchestrator_identity(payload):
        return
    conv_id = str(payload.get("conversationId") or "default")
    try:
        shared = store or PresenceStoreAdapter()
        root_id, _ = VerificationStoreAdapter(store=shared).resolve_tree_identity(conv_id)
        adapter = SessionRuntimeStateAdapter(store=shared)
        _safe_flags_op("update_flags", root_id, lambda: adapter.update_flags(root_id, explicit_orchestrator=True), {})
    except Exception as exc:
        append_diagnostic_log("session_lifecycle", f"Falha segura no session-start '{conv_id}': {exc}")


def enforce_pre_tool_orchestrator_mcp_guard(payload: dict[str, Any], store: PresenceStoreAdapter | None = None) -> dict[str, Any]:
    """Aplica allowlist física de MCP para o orchestrator antes de process_pre_tool_gate."""
    conv_id = str(payload.get("conversationId") or "default")
    shared = store or PresenceStoreAdapter()
    root_id, stored_role = VerificationStoreAdapter(store=shared).resolve_tree_identity(conv_id)
    adapter = SessionRuntimeStateAdapter(store=shared)
    flags = _safe_flags_op("get_flags", root_id, lambda: adapter.get_flags(root_id), _EMPTY_FLAGS)

    if has_explicit_orchestrator_identity(payload) and not flags["explicit_orchestrator"]:
        updated = _safe_flags_op("update_flags", root_id, lambda: adapter.update_flags(root_id, explicit_orchestrator=True), {})
        if updated:
            flags = updated

    effective_role = "orchestrator" if flags["explicit_orchestrator"] else stored_role
    is_orch = detect_orchestrator_session(payload, effective_role, flags["has_spawned_subagent"], flags["has_direct_edit"])
    tool_name, args = _extract_tool_and_args(payload)
    if tool_name in {"invoke_subagent", "run_workflow", "swarm"}:
        parent_root = shared.get_parent_root_id(conv_id) or (
            shared.get_parent_root_id(root_id) if root_id != conv_id else ""
        )
        allowed_depth, depth_reason = evaluate_sub_orchestrator_recursion_guard(parent_root, tool_name, args)
        if not allowed_depth:
            return {"decision": "deny", "reason": depth_reason}
    if conv_id == root_id:
        mcp_target = extract_mcp_server_and_tool(tool_name, args)
        if mcp_target is not None:
            mcp_res = evaluate_orchestrator_mcp_access(is_orch, mcp_target[0], mcp_target[1])
            if mcp_res.get("decision") == "deny":
                return mcp_res
    return {"decision": "allow"}


def record_approved_pre_tool_activity(payload: dict[str, Any], store: PresenceStoreAdapter | None = None) -> None:
    """Registra flags e atualiza sessão lazy apenas após process_pre_tool_gate aprovar a chamada."""
    tool_name, args = _extract_tool_and_args(payload)
    if tool_name not in DELEGATION_TOOLS and tool_name not in EDIT_TOOLS:
        return
    conv_id = str(payload.get("conversationId") or "default")
    workspaces = [str(w) for w in (payload.get("workspacePaths") or []) if w]
    shared = store or PresenceStoreAdapter()
    root_id, _ = VerificationStoreAdapter(store=shared).resolve_tree_identity(conv_id)
    adapter = SessionRuntimeStateAdapter(store=shared)
    flags = _safe_flags_op("get_flags", root_id, lambda: adapter.get_flags(root_id), _EMPTY_FLAGS)
    goal = str(payload.get("lastUserInput") or "").strip()
    updates: dict[str, bool] = {}

    if tool_name in DELEGATION_TOOLS:
        if conv_id == root_id and not flags["has_spawned_subagent"]:
            updates["has_spawned_subagent"] = True
        sub_name = str(args.get("TypeName") or args.get("subagent") or args.get("agent") or args.get("name") or tool_name).strip()
        touched = _safe_lazy_session_touch(
            workspaces, root_id, phase="delegating", goal=goal,
            subagents=[sub_name] if sub_name else None, note=f"subagent:{sub_name}" if sub_name else f"tool:{tool_name}",
        )
    else:
        if conv_id == root_id and not flags["has_direct_edit"]:
            updates["has_direct_edit"] = True
        edited = str(args.get("Path") or args.get("TargetFile") or args.get("file_path") or args.get("path") or "").strip()
        touched = _safe_lazy_session_touch(workspaces, root_id, phase="implementing", goal=goal, files=[edited] if edited else None)

    if touched and not flags["session_manifest_initialized"]:
        updates["session_manifest_initialized"] = True
    if updates:
        _safe_flags_op("update_flags", root_id, lambda: adapter.update_flags(root_id, **updates), {})


def record_post_tool_session_activity(
    payload: dict[str, Any], store: PresenceStoreAdapter | None = None, touched_changed: bool | None = None
) -> None:
    """Sincroniza no manifesto arquivos tocados via run_command após process_post_tool_gate."""
    if touched_changed is False:
        return
    tool_name, _ = _extract_tool_and_args(payload)
    if tool_name != "run_command":
        return
    conv_id = str(payload.get("conversationId") or "default")
    workspaces = [str(w) for w in (payload.get("workspacePaths") or []) if w]
    shared = store or PresenceStoreAdapter()
    vstore = VerificationStoreAdapter(store=shared)
    root_id, _ = vstore.resolve_tree_identity(conv_id)
    touched_files = [str(p) for p in (vstore.get_tree_state(root_id).get("touched_files") or []) if p]
    if touched_files and _safe_lazy_session_touch(
        workspaces, root_id, phase="implementing", files=touched_files, skip_if_files_present=(touched_changed is None)
    ):
        adapter = SessionRuntimeStateAdapter(store=shared)
        _safe_flags_op("update_flags", root_id, lambda: adapter.update_flags(root_id, session_manifest_initialized=True), {})


def _resolve_root_stop_context(payload: dict[str, Any], store: PresenceStoreAdapter | None = None) -> tuple[str, dict[str, Any], str, bool] | None:
    if str(payload.get("terminationReason") or "") != "NO_TOOL_CALL" or payload.get("fullyIdle") is False:
        return None
    conv_id = str(payload.get("conversationId") or "default")
    vstore = VerificationStoreAdapter(store=store or PresenceStoreAdapter())
    root_id, _ = vstore.resolve_tree_identity(conv_id)
    if conv_id != root_id:
        return None
    tstate = vstore.get_tree_state(root_id)
    if bool(tstate.get("dirty_code", False)):
        return None
    workspaces = [str(w) for w in (payload.get("workspacePaths") or []) if w]
    proj_ws, is_git_repo = detect_real_project_workspace(workspaces)
    return root_id, tstate, proj_ws, is_git_repo


def evaluate_mvi_stop_guard(payload: dict[str, Any], store: PresenceStoreAdapter | None = None) -> dict[str, Any]:
    """Avalia aviso único de contexto ausente (SQLite-first .agents/project.db|.sql ou MVI legado)."""
    shared = store or PresenceStoreAdapter()
    ctx = _resolve_root_stop_context(payload, store=shared)
    if ctx is None:
        return {"decision": "allow"}
    root_id, tstate, proj_ws, is_git_repo = ctx
    has_context = (has_project_db_store(proj_ws) or has_mvi_context_dir(proj_ws)) if proj_ws else False
    adapter = SessionRuntimeStateAdapter(store=shared)
    flags = _safe_flags_op("get_flags", root_id, lambda: adapter.get_flags(root_id), _EMPTY_FLAGS)
    if should_trigger_mvi_stop_guard(is_git_repo, has_context, flags["mvi_guard_prompted"], bool(tstate.get("touched_files"))):
        _safe_flags_op("update_flags", root_id, lambda: adapter.update_flags(root_id, mvi_guard_prompted=True), {})
        return {"decision": "continue", "reason": MVI_STOP_GUARD_REASON}
    return {"decision": "allow"}


def _resolve_commit_target_workspace(
    payload: dict[str, Any], tstate: dict[str, Any], proj_ws: str, is_git_repo: bool
) -> tuple[str, bool]:
    touched_files = [str(p) for p in (tstate.get("touched_files") or []) if p]
    if not touched_files:
        return "", False
    workspaces = [str(w) for w in (payload.get("workspacePaths") or []) if w]
    repo_root, ws_canon = resolve_repo_root(workspaces) if workspaces else ("", "")
    touched_root = resolve_touched_repo_root(touched_files, ws_canon, repo_root)
    if touched_root:
        return detect_real_project_workspace([touched_root])
    return proj_ws, is_git_repo


def finalize_approved_stop_session(
    payload: dict[str, Any], stop_result: dict[str, Any], store: PresenceStoreAdapter | None = None
) -> dict[str, Any]:
    """Fecha manifesto ativo como completed e enfileira lembrete não-bloqueante de commit quando aplicável."""
    if stop_result.get("decision") != "allow":
        return stop_result
    ctx = _resolve_root_stop_context(payload, store=store)
    if ctx is None:
        return {"decision": "allow"}
    root_id, tstate, proj_ws, is_git_repo = ctx

    if proj_ws and session_manifest_exists(proj_ws, root_id):
        try:
            current = read_session_manifest(proj_ws, root_id)
            if str(current.get("status", "")).strip().lower() not in CLOSED_SESSION_STATUSES:
                session_bundle(
                    proj_ws, "close", root_id, status="completed",
                    summary="Sessão encerrada automaticamente após aprovação no Stop Gate.",
                )
        except (OSError, ValueError) as exc:
            append_diagnostic_log("session_lifecycle", f"Falha segura ao fechar sessão '{root_id}': {exc}")

    commit_ws, commit_is_git = _resolve_commit_target_workspace(payload, tstate, proj_ws, is_git_repo)
    if commit_is_git and has_uncommitted_git_changes(commit_ws):
        reminder = format_commit_reminder(True)
        if reminder:
            try:
                JitNotesStateAdapter(store or PresenceStoreAdapter()).enqueue_pending_jit_context(root_id, reminder)
            except Exception as exc:
                append_diagnostic_log(
                    "session_lifecycle",
                    f"Falha segura ao enfileirar lembrete de commit '{root_id}': {exc}",
                )
    return {"decision": "allow"}

# Role: service
"""Serviço de diagnóstico de workspace (doctor), session bundles e hint MVI no SessionStart."""

from datetime import datetime, timezone
from typing import Any

from suite.adapters.tmp_workspace_adapter import collect_tmp_entries
from suite.adapters.workspace_session_adapter import (
    check_presence_db_integrity,
    collect_mvi_workspace,
    collect_session_entries,
    has_mvi_context_dir,
    is_existing_workspace_dir,
    read_session_manifest,
    write_session_manifest,
)
from suite.policies.context_mvi_policy import format_session_start_hint, validate_mvi_context
from suite.policies.session_bundle_policy import (
    apply_session_update,
    build_session_manifest,
    close_session_manifest,
    plan_session_cleanup,
    validate_session_id,
)
from suite.policies.task_graph_policy import plan_tmp_cleanup
from suite.services.runtime_env_service import get_suite_status

VALID_SESSION_ACTIONS = frozenset({"init", "update", "close"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def workspace_doctor(workspace: str = ".") -> dict[str, Any]:
    """Executa diagnóstico unificado do workspace: mvi, venv, tmp_expired e presence_db."""
    mvi_present, mvi_files, existing_paths = collect_mvi_workspace(workspace)
    if mvi_present:
        mvi_eval = validate_mvi_context(mvi_files, existing_paths, max_lines=200)
        mvi_status = "ok" if mvi_eval["ok"] else "invalid"
        mvi_block: dict[str, Any] = {"present": True, "status": mvi_status, **mvi_eval}
    else:
        mvi_block = {
            "present": False,
            "status": "missing",
            "ok": False,
            "file_count": 0,
            "violations": [],
            "checked_files": [],
        }

    status_info = get_suite_status()
    venv_info = status_info.get("venv", {}) if isinstance(status_info, dict) else {}
    venv_ready = bool(venv_info.get("ready", False))
    venv_block: dict[str, Any] = {
        "ready": venv_ready,
        "ok": venv_ready,
        "status": "ok" if venv_ready else "missing_or_unready",
        "active_python": str(status_info.get("active_python", "")),
        "version": str(status_info.get("version", "")),
    }

    raw_db = check_presence_db_integrity()
    presence_db_block: dict[str, Any] = {
        "exists": bool(raw_db.get("exists", False)),
        "ok": bool(raw_db.get("ok", False)),
        "error": str(raw_db.get("error", "")),
        "path": str(raw_db.get("path", "")),
        "integrity": str(raw_db.get("integrity", "")),
        "foreign_key_errors": int(raw_db.get("foreign_key_errors", 0)),
    }

    tmp_entries, tmp_now_ts = collect_tmp_entries(workspace)
    tmp_plan = plan_tmp_cleanup(tmp_entries, now_ts=tmp_now_ts, external_days=7, task_days=30)
    session_entries, sess_now_ts = collect_session_entries(workspace)
    session_plan = plan_session_cleanup(session_entries, now_ts=sess_now_ts, session_days=7)

    expired_paths = [str(item["path"]) for item in tmp_plan["remove"] + session_plan["remove"]]
    active_sessions = sum(
        1 for item in session_entries if str(item.get("status", "active")).strip().lower() == "active"
    )
    tmp_expired_block: dict[str, Any] = {
        "expired_count": len(expired_paths),
        "expired_paths": expired_paths,
        "active_sessions": active_sessions,
    }

    has_error = (
        not presence_db_block["ok"]
        or not venv_block["ok"]
        or mvi_block["status"] == "invalid"
    )
    has_warning = mvi_block["status"] == "missing" or tmp_expired_block["expired_count"] > 0
    severity = "error" if has_error else ("warning" if has_warning else "healthy")
    overall_ok = not has_error

    return {
        "ok": overall_ok,
        "severity": severity,
        "workspace": workspace,
        "mvi": mvi_block,
        "venv": venv_block,
        "tmp_expired": tmp_expired_block,
        "presence_db": presence_db_block,
    }


def session_bundle(
    workspace: str,
    action: str,
    session_id: str,
    goal: str = "",
    mode: str = "light",
    phase: str | None = None,
    files: list[str] | None = None,
    note: str | None = None,
    status: str | None = None,
    summary: str | None = None,
    subagents: list[str] | None = None,
) -> dict[str, Any]:
    """Orquestra ciclo de vida (init, update, close) de session bundles em .tmp/sessions/<id>/."""
    cleaned_action = str(action).strip().lower()
    if cleaned_action not in VALID_SESSION_ACTIONS:
        raise ValueError(
            f"Ação de session_bundle inválida: {action!r}. Valores aceitos: {sorted(VALID_SESSION_ACTIONS)}."
        )
    safe_id = validate_session_id(session_id)
    now_iso = _utc_now_iso()

    if cleaned_action == "init":
        manifest = build_session_manifest(safe_id, goal=goal, now_iso=now_iso, mode=mode)
    elif cleaned_action == "update":
        current = read_session_manifest(workspace, safe_id)
        manifest = apply_session_update(
            current,
            now_iso=now_iso,
            phase=phase,
            files=files,
            note=note,
            subagents=subagents,
        )
    else:
        current = read_session_manifest(workspace, safe_id)
        manifest = close_session_manifest(
            current,
            now_iso=now_iso,
            status=status or "completed",
            summary=summary or "",
        )

    manifest_path = write_session_manifest(workspace, safe_id, manifest)
    return {
        "ok": True,
        "action": cleaned_action,
        "session_id": safe_id,
        "manifest_path": str(manifest_path),
        "manifest": manifest,
    }


def build_session_start_workspace_hint(workspace_paths: list[str]) -> str:
    """Retorna hint de 1 linha se o primeiro workspace válido tiver MVI ausente/inválido ou DB corrompido."""
    for raw_ws in workspace_paths:
        cleaned = str(raw_ws).strip()
        if not cleaned or not is_existing_workspace_dir(cleaned):
            continue
        if not has_mvi_context_dir(cleaned):
            mvi_status = "missing"
        else:
            mvi_present, mvi_files, existing_paths = collect_mvi_workspace(cleaned)
            if mvi_present:
                mvi_eval = validate_mvi_context(mvi_files, existing_paths, max_lines=200)
                mvi_status = "ok" if mvi_eval["ok"] else "invalid"
            else:
                # .oac.json presente sem diretório .agents/context/ preserva compatibilidade legada.
                mvi_status = "ok"
        presence_db = check_presence_db_integrity()
        return format_session_start_hint(
            mvi_status=mvi_status,
            presence_db_ok=bool(presence_db.get("ok", True)),
            venv_ready=True,
        )
    return ""

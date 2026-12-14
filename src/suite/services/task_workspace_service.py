# Role: service
"""Serviço de orquestração para tarefas (.agents/project.db ou .tmp/tasks/), limpeza .tmp/ e links Markdown."""

from typing import Any

from suite.adapters.plugin_data_paths import presence_db_path
from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.project_db_tasks_adapter import ProjectDbTasksAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.adapters.tmp_workspace_adapter import (
    collect_markdown_workspace,
    collect_tmp_entries,
    complete_subtask_record,
    read_feature_workspace,
    remove_tmp_entries,
)
from suite.adapters.workspace_session_adapter import collect_session_entries
from suite.policies.markdown_link_policy import find_broken_markdown_links
from suite.policies.session_bundle_policy import CLOSED_SESSION_STATUSES, plan_session_cleanup
from suite.policies.task_graph_policy import evaluate_task_graph, plan_tmp_cleanup, select_ready_batch
from suite.policies.task_schema_policy import validate_subtasks_schema_v2
from suite.services.checkpoint_service import cleanup_expired_checkpoints_and_worktrees


def _read_feature_tasks(workspace: str, feature: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Lê subtarefas de .agents/project.db quando a feature existe lá; caso contrário usa .tmp/tasks/."""
    db_tasks = ProjectDbTasksAdapter()
    if db_tasks.has_feature(workspace, feature):
        payload = db_tasks.read_feature_tasks(workspace, feature)
        return (
            {"feature": payload.get("feature", feature), "status": payload.get("status", "active")},
            list(payload.get("subtasks", [])),
        )
    return read_feature_workspace(workspace, feature)


def tasks_status(
    workspace: str,
    feature: str,
    save_tasks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Retorna progresso agregado e integridade do DAG de subtarefas; persiste save_tasks antes, se informado."""
    saved_info: dict[str, Any] | None = None
    if save_tasks is not None:
        if not isinstance(save_tasks, list):
            raise ValueError("save_tasks deve ser uma lista de subtarefas.")
        saved_info = save_feature_tasks(workspace, feature, save_tasks)
        if not saved_info.get("ok"):
            return saved_info
    task_doc, subtasks = _read_feature_tasks(workspace, feature)
    schema = validate_subtasks_schema_v2(subtasks)
    report = evaluate_task_graph(subtasks)
    has_graph_error = report["has_cycle"] or bool(report["missing_dependencies"])
    has_schema_error = not schema["ok"]
    payload: dict[str, Any] = {
        "ok": not has_graph_error and not has_schema_error,
        "feature": str(task_doc.get("feature", feature)),
        "task_status": str(task_doc.get("status", "active")),
        "schema_errors": schema["schema_errors"],
        **report,
    }
    if saved_info is not None:
        payload["persisted"] = bool(saved_info.get("persisted"))
        payload["upserted_count"] = int(saved_info.get("upserted_count", 0))
    if has_schema_error:
        payload["error"] = f"Schema v2 inválido em {len(schema['schema_errors'])} subtarefa(s)."
    return payload


def tasks_ready(workspace: str, feature: str, max_parallel: int = 4) -> dict[str, Any]:
    """Calcula a próxima onda de subtarefas prontas com disjunção estrita de arquivos."""
    task_doc, subtasks = _read_feature_tasks(workspace, feature)
    schema = validate_subtasks_schema_v2(subtasks)
    if not schema["ok"]:
        return {
            "ok": False,
            "feature": str(task_doc.get("feature", feature)),
            "batch": [],
            "deferred_conflicts": [],
            "schema_errors": schema["schema_errors"],
            "error": f"Schema v2 inválido em {len(schema['schema_errors'])} subtarefa(s).",
        }
    graph = evaluate_task_graph(schema["normalized_subtasks"])
    if graph["has_cycle"] or graph["missing_dependencies"]:
        return {
            "ok": False,
            "feature": str(task_doc.get("feature", feature)),
            "batch": [],
            "deferred_conflicts": [],
            "has_cycle": graph["has_cycle"],
            "cycle_nodes": graph["cycle_nodes"],
            "missing_dependencies": graph["missing_dependencies"],
            "error": "Grafo de subtarefas inválido (ciclo ou dependência ausente).",
        }

    selection = select_ready_batch(schema["normalized_subtasks"], max_parallel=max_parallel)
    return {
        "ok": True,
        "feature": str(task_doc.get("feature", feature)),
        "max_parallel": max_parallel,
        "batch": selection["batch"],
        "deferred_conflicts": selection["deferred_conflicts"],
    }


def tasks_complete(
    workspace: str,
    feature: str,
    subtask_id: str,
    summary: str,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Marca uma subtarefa como concluída atomicamente e atualiza o resumo da feature."""
    db_tasks = ProjectDbTasksAdapter()
    if db_tasks.has_feature(workspace, feature):
        updated = db_tasks.complete_subtask(workspace, feature, subtask_id, summary)
        if agent_id:
            updated["agent_id"] = agent_id
        return {
            "ok": True,
            **updated,
        }
    updated = complete_subtask_record(workspace, feature, subtask_id, summary, agent_id=agent_id)
    return {
        "ok": True,
        **updated,
    }


def save_feature_tasks(
    workspace: str,
    feature: str,
    subtasks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Persiste subtarefas em .agents/project.db quando o project store estiver habilitado."""
    if not ProjectDbCoreAdapter.has_project_store(workspace):
        return {
            "ok": False,
            "feature": str(feature),
            "persisted": False,
            "error": "Project store (.agents/project.db ou .agents/project.sql) não encontrado.",
        }
    result = ProjectDbTasksAdapter().upsert_feature_tasks(workspace, feature, subtasks)
    return {
        **result,
        "persisted": True,
    }


def _collect_active_session_ids(
    workspace: str,
    session_entries: list[dict[str, Any]],
    now_ts: float,
    data_dir: Any = None,
) -> set[str]:
    """Combina sessões abertas em .tmp/sessions/ com sessões ativas no PresenceStoreAdapter."""
    active: set[str] = set()
    for entry in session_entries:
        sid = str(entry.get("session_id") or "").strip()
        status = str(entry.get("status", "active")).strip().lower()
        if sid and status not in CLOSED_SESSION_STATUSES:
            active.add(sid)
            if len(sid) > 48:
                active.add(sid[:48])
    repo_root, _ = resolve_repo_root([workspace])
    store = PresenceStoreAdapter(db_path=presence_db_path(data_dir)) if data_dir else PresenceStoreAdapter()
    peers = PresenceGraphAdapter(store).list_active_peers("__tmp_clean__", repo_root, now_ts)
    for peer in peers:
        for raw_sid in (peer.get("conversation_id"), peer.get("root_session_id"), *(peer.get("member_ids") or ())):
            sid = str(raw_sid or "").strip()
            if sid:
                active.add(sid)
                if len(sid) > 48:
                    active.add(sid[:48])
    return active


def tmp_clean(
    workspace: str,
    external_days: int = 7,
    task_days: int = 30,
    dry_run: bool = False,
    session_days: int = 7,
    checkpoint_days: int = 7,
    worktree_days: int = 7,
    data_dir: str | None = None,
) -> dict[str, Any]:
    """Avalia e opcionalmente remove artefatos expirados em .tmp/, checkpoints e worktrees, protegendo ativos."""
    entries, now_ts = collect_tmp_entries(workspace)
    plan = plan_tmp_cleanup(entries, now_ts=now_ts, external_days=external_days, task_days=task_days)
    session_entries, sess_now_ts = collect_session_entries(workspace)
    sess_plan = plan_session_cleanup(session_entries, now_ts=sess_now_ts, session_days=session_days)
    planned_remove = plan["remove"] + sess_plan["remove"]
    planned_keep = plan["keep"] + sess_plan["keep"]
    planned_paths = [item["path"] for item in planned_remove]

    if dry_run:
        removed_paths = planned_paths
    else:
        removed_paths = remove_tmp_entries(workspace, planned_paths)

    active_session_ids = _collect_active_session_ids(workspace, session_entries, sess_now_ts, data_dir=data_dir)
    checkpoints_cleanup = cleanup_expired_checkpoints_and_worktrees(
        workspace,
        active_session_ids=active_session_ids,
        checkpoint_days=checkpoint_days,
        worktree_days=worktree_days,
        dry_run=dry_run,
        data_dir=data_dir,
    )

    removed_set = set(removed_paths)
    return {
        "ok": bool(checkpoints_cleanup.get("ok", True)),
        "dry_run": bool(dry_run),
        "external_days": external_days,
        "task_days": task_days,
        "session_days": session_days,
        "checkpoint_days": checkpoint_days,
        "worktree_days": worktree_days,
        "removed": planned_remove if dry_run else [item for item in planned_remove if item["path"] in removed_set],
        "kept": planned_keep,
        "removed_count": len(removed_paths),
        "kept_count": len(planned_keep),
        "checkpoints_cleanup": checkpoints_cleanup,
    }


def audit_markdown_links(workspace: str) -> dict[str, Any]:
    """Audita links relativos Markdown no escopo do workspace e reporta destinos quebrados."""
    doc_files, existing_paths = collect_markdown_workspace(workspace)
    broken_links = find_broken_markdown_links(doc_files, existing_paths)
    if broken_links:
        details = "; ".join(
            f"{item['file']}:{item['line']} -> {item['target']}" for item in broken_links
        )
        message = f"Encontrados {len(broken_links)} link(s) Markdown quebrado(s): {details}"
    else:
        message = f"Todos os links relativos válidos ({len(doc_files)} arquivo(s) Markdown auditado(s))."

    return {
        "ok": len(broken_links) == 0,
        "checked_files": len(doc_files),
        "broken_links": broken_links,
        "message": message,
    }

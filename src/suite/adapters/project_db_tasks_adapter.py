# Role: adapter
"""Adaptador SQLite WAL para persistência e leitura de tarefas e dependências de projeto."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter

_LOGGER = logging.getLogger(__name__)
_VALID_STATUSES = frozenset({"pending", "active", "in_progress", "completed", "blocked"})
_U7_ARCH_ROLES = frozenset({"entity", "value", "policy", "port", "adapter", "service", "controller"})
_UPSERT_SQL = (
    "INSERT INTO tasks (feature, subtask_id, title, role, target_files, context_files, reference_files, status, summary, updated_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(feature, subtask_id) DO UPDATE SET title = excluded.title, role = excluded.role, "
    "target_files = excluded.target_files, context_files = excluded.context_files, "
    "reference_files = excluded.reference_files, status = excluded.status, summary = excluded.summary, "
    "updated_at = excluded.updated_at;"
)


def _resolve_suggested_agent(role: str) -> str:
    return "coder" if role.lower() in _U7_ARCH_ROLES else role


def _clean_required(value: str, label: str) -> str:
    cleaned = str(value).strip()
    if not cleaned:
        raise ValueError(f"Identificador '{label}' não pode ser vazio.")
    return cleaned


def _dedup_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(text for item in raw if (text := str(item).strip())))


def _extract_target_files(subtask: dict[str, Any]) -> list[str]:
    items = [p for key in ("target_files", "files", "deliverables") for p in _dedup_str_list(subtask.get(key))]
    return list(dict.fromkeys(items))


def _decode_target_files(raw_json: str, subtask_id: str) -> list[str]:
    try:
        parsed = json.loads(raw_json)
    except ValueError as exc:
        _LOGGER.warning("JSON inválido em target_files da subtarefa %s: %s", subtask_id, exc)
        return []
    return _dedup_str_list(parsed)


def _serialize_context_list(raw: Any, field_name: str, subtask_id: str) -> str:
    if raw is None:
        return "[]"
    if not isinstance(raw, list):
        raise ValueError(f"Campo '{field_name}' da subtarefa '{subtask_id}' deve ser uma lista.")
    items: list[str | dict[str, Any]] = []
    seen_str: set[str] = set()
    for entry in raw:
        if isinstance(entry, str):
            text = entry.strip()
            if text and text not in seen_str:
                seen_str.add(text)
                items.append(text)
        elif isinstance(entry, dict):
            items.append(dict(entry))
        else:
            raise ValueError(
                f"Campo '{field_name}' da subtarefa '{subtask_id}' aceita apenas strings ou objetos JSON."
            )
    return json.dumps(items, ensure_ascii=False)


def _decode_context_list(raw_json: Any, field_name: str, subtask_id: str) -> list[str | dict[str, Any]]:
    if raw_json is None:
        return []
    text = str(raw_json).strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        _LOGGER.warning("JSON inválido em %s da subtarefa %s: %s", field_name, subtask_id, exc)
        return []
    if not isinstance(parsed, list):
        _LOGGER.warning("Formato não-lista em %s da subtarefa %s: %s", field_name, subtask_id, type(parsed).__name__)
        return []
    items: list[str | dict[str, Any]] = []
    for entry in parsed:
        if isinstance(entry, str):
            cleaned = entry.strip()
            if cleaned:
                items.append(cleaned)
        elif isinstance(entry, dict):
            items.append(dict(entry))
    return items


def _begin_immediate(conn: sqlite3.Connection) -> None:
    # Desativa transação implícita do sqlite3 para controlar BEGIN IMMEDIATE explicitamente.
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE;")


class ProjectDbTasksAdapter:
    """Persistência relacional de tarefas e dependências DAG em .agents/project.db + project.sql."""

    def __init__(self, core: ProjectDbCoreAdapter | None = None) -> None:
        self._core = core if core is not None else ProjectDbCoreAdapter()

    def _sql_meta(self, workspace: str | Path, sql_path: Path) -> dict[str, Any]:
        if self._core.is_sql_export_deferred(workspace):
            return {"sql_path": "", "sql_deferred": True}
        return {"sql_path": str(sql_path)}

    def has_feature(self, workspace: str | Path, feature: str) -> bool:
        """Retorna True se .agents/project.db ou .sql existir e contiver linhas para feature."""
        cleaned = str(feature).strip()
        if not cleaned or not self._core.has_project_store(workspace):
            return False
        with closing(self._core.connect_ro(workspace)) as conn:
            row = conn.execute("SELECT 1 FROM tasks WHERE feature = ? LIMIT 1;", (cleaned,)).fetchone()
        return row is not None

    def upsert_feature_tasks(
        self, workspace: str | Path, feature: str, subtasks: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Insere ou atualiza tarefas e dependências da feature em transação BEGIN IMMEDIATE."""
        feat = _clean_required(feature, "feature")
        now_iso = datetime.now(timezone.utc).isoformat()
        rows: list[tuple[str, str, str, str, str, str, str, str, str, str]] = []
        deps: list[tuple[str, str, str]] = []
        for item in subtasks:
            if not isinstance(item, dict):
                raise ValueError("Cada subtarefa deve ser um dicionário.")
            sub_id = _clean_required(str(item.get("subtask_id", item.get("id", ""))), "subtask_id")
            title = str(item.get("title", sub_id)).strip() or sub_id
            raw_role = str(item.get("role") or "").strip()
            raw_agent = str(item.get("suggested_agent") or "").strip()
            role = raw_agent if (raw_agent and raw_role.lower() in _U7_ARCH_ROLES) else (raw_role or raw_agent or "coder")
            status = str(item.get("status", "pending")).strip().lower()
            if status not in _VALID_STATUSES:
                raise ValueError(f"Status inválido para subtarefa '{sub_id}': {status!r}")
            files_json = json.dumps(_extract_target_files(item), ensure_ascii=False)
            context_json = _serialize_context_list(item.get("context_files"), "context_files", sub_id)
            reference_json = _serialize_context_list(item.get("reference_files"), "reference_files", sub_id)
            summary = str(item.get("summary", item.get("completion_summary", "")) or "")
            updated_at = str(item.get("updated_at", "")).strip() or now_iso
            rows.append((feat, sub_id, title, role, files_json, context_json, reference_json, status, summary, updated_at))
            deps.extend((feat, sub_id, dep_id) for dep_id in _dedup_str_list(item.get("depends_on")))

        with closing(self._core.connect_rw(workspace)) as conn:
            _begin_immediate(conn)
            try:
                conn.executemany(_UPSERT_SQL, rows)
                if rows:
                    ids = [r[1] for r in rows]
                    marks = ", ".join("?" for _ in ids)
                    conn.execute(
                        f"DELETE FROM task_dependencies WHERE feature = ? AND subtask_id IN ({marks});",
                        (feat, *ids),
                    )
                if deps:
                    conn.executemany(
                        "INSERT OR IGNORE INTO task_dependencies (feature, subtask_id, depends_on) VALUES (?, ?, ?);",
                        deps,
                    )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        sql_path = self._core.export_deterministic_sql(workspace)
        return {"ok": True, "feature": feat, "upserted_count": len(rows), "dependency_count": len(deps), **self._sql_meta(workspace, sql_path)}

    def read_feature_tasks(self, workspace: str | Path, feature: str) -> dict[str, Any]:
        """Lê tarefas e dependências no formato compatível com task_workspace_service e task_graph_policy."""
        feat = _clean_required(feature, "feature")
        if not self._core.has_project_store(workspace):
            raise FileNotFoundError(f"Feature '{feat}' não encontrada em .agents/project.db.")
        with closing(self._core.connect_ro(workspace)) as conn:
            task_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(tasks);").fetchall()}
            ctx_col = "context_files" if "context_files" in task_cols else "'[]' AS context_files"
            ref_col = "reference_files" if "reference_files" in task_cols else "'[]' AS reference_files"
            task_rows = conn.execute(
                f"SELECT subtask_id, title, role, target_files, {ctx_col}, {ref_col}, status, summary, updated_at "
                "FROM tasks WHERE feature = ? ORDER BY subtask_id ASC;",
                (feat,),
            ).fetchall()
            if not task_rows:
                raise FileNotFoundError(f"Feature '{feat}' não encontrada em .agents/project.db.")
            dep_rows = conn.execute(
                "SELECT subtask_id, depends_on FROM task_dependencies "
                "WHERE feature = ? ORDER BY subtask_id ASC, depends_on ASC;",
                (feat,),
            ).fetchall()
        deps_by_sub: dict[str, list[str]] = {}
        for row in dep_rows:
            deps_by_sub.setdefault(str(row["subtask_id"]), []).append(str(row["depends_on"]))
        subtasks: list[dict[str, Any]] = []
        for row in task_rows:
            sub_id = str(row["subtask_id"])
            role = str(row["role"]).strip() or "coder"
            target_files = _decode_target_files(str(row["target_files"]), sub_id)
            context_files = _decode_context_list(row["context_files"], "context_files", sub_id)
            reference_files = _decode_context_list(row["reference_files"], "reference_files", sub_id)
            summary = str(row["summary"])
            subtasks.append({
                "id": sub_id, "subtask_id": sub_id, "title": str(row["title"]),
                "role": role, "suggested_agent": _resolve_suggested_agent(role), "status": str(row["status"]).strip().lower(),
                "target_files": target_files, "files": list(target_files),
                "context_files": context_files, "reference_files": reference_files,
                "depends_on": deps_by_sub.get(sub_id, []), "summary": summary,
                "completion_summary": summary, "updated_at": str(row["updated_at"]),
            })
        task_status = "completed" if subtasks and all(s["status"] == "completed" for s in subtasks) else "active"
        return {"feature": feat, "status": task_status, "subtasks": subtasks}

    def complete_subtask(self, workspace: str | Path, feature: str, subtask_id: str, summary: str = "") -> dict[str, Any]:
        """Marca uma subtarefa como completed, grava summary/updated_at e exporta .agents/project.sql."""
        feat = _clean_required(feature, "feature")
        sub_id = _clean_required(subtask_id, "subtask_id")
        if not self._core.has_project_store(workspace):
            raise FileNotFoundError(f"Feature '{feat}' não encontrada em .agents/project.db.")
        now_iso = datetime.now(timezone.utc).isoformat()
        with closing(self._core.connect_rw(workspace)) as conn:
            _begin_immediate(conn)
            try:
                cur = conn.execute(
                    "UPDATE tasks SET status = 'completed', summary = ?, updated_at = ? WHERE feature = ? AND subtask_id = ?;",
                    (str(summary), now_iso, feat, sub_id),
                )
                if cur.rowcount == 0:
                    raise FileNotFoundError(f"Subtarefa '{sub_id}' não encontrada na feature '{feat}'.")
                counts = conn.execute(
                    "SELECT COUNT(*) AS total, SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed "
                    "FROM tasks WHERE feature = ?;",
                    (feat,),
                ).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        sql_path = self._core.export_deterministic_sql(workspace)
        total = int(counts["total"]) if counts is not None else 0
        completed = int(counts["completed"] or 0) if counts is not None else 0
        return {
            "feature": feat, "subtask_id": sub_id, "status": "completed", "summary": str(summary),
            "completed_count": completed, "total_subtasks": total,
            "task_status": "completed" if total > 0 and completed >= total else "active",
            "completed_at": now_iso, "updated_at": now_iso, **self._sql_meta(workspace, sql_path),
        }

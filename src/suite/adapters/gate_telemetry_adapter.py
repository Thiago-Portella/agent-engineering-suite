# Role: adapter
"""Adaptador SQLite para leitura de knowledge_notes e registro/resumo de telemetria de gates."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from suite.adapters.git_checkpoint_adapter import list_checkpoint_refs
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, SchemaDowngradeError
from suite.adapters.repo_root_adapter import has_git_marker
from suite.policies.checkpoint_policy import AUTO_SESSION_LABEL
from suite.policies.efficacy_telemetry_policy import summarize_efficacy_telemetry
from suite.policies.gate_telemetry_policy import summarize_gate_telemetry
from suite.policies.memory_notes_policy import _note_sort_key, normalize_path_globs

_LOGGER = logging.getLogger(__name__)
_SCOPED_NOTES_CACHE_MAX = 128
_SCOPED_NOTES_CACHE: dict[tuple[Any, ...], list[dict[str, Any]]] = {}


def _has_existing_store(workspace: str | Path) -> bool:
    return ProjectDbCoreAdapter.has_project_store(workspace)


def _stat_sig(path: Path) -> tuple[int, int, int, int] | None:
    if not path.is_file():
        return None
    try:
        st = path.stat()
    except OSError as exc:
        _LOGGER.debug("Falha transitória ao inspecionar stat de '%s': %s", path.name, exc)
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _scoped_cache_key(workspace: str | Path) -> tuple[Any, ...]:
    db_path = ProjectDbCoreAdapter.project_db_path(workspace)
    sql_path = ProjectDbCoreAdapter.project_sql_path(workspace)
    wal_path = Path(f"{db_path}-wal")
    return (str(db_path.resolve(strict=False)), _stat_sig(db_path), _stat_sig(wal_path), _stat_sig(sql_path))


def _fetch_knowledge_notes_ro(workspace: str | Path, *, scoped_only: bool = False) -> list[dict[str, Any]] | None:
    """Lê knowledge_notes em modo RO com fallback defensivo para bancos v12 sem path_globs."""
    if not _has_existing_store(workspace):
        return []
    query = (
        "SELECT id, kind, priority, topic, body, path_globs, updated_at FROM knowledge_notes "
        "WHERE path_globs != '' AND path_globs != '[]';"
        if scoped_only
        else "SELECT id, kind, priority, topic, body, path_globs, updated_at FROM knowledge_notes;"
    )
    try:
        with closing(ProjectDbCoreAdapter.connect_ro(workspace)) as conn:
            try:
                rows = conn.execute(query).fetchall()
            except sqlite3.OperationalError as exc:
                if "path_globs" not in str(exc).lower():
                    raise
                if scoped_only:
                    return []
                rows = conn.execute(
                    "SELECT id, kind, priority, topic, body, '[]' AS path_globs, updated_at FROM knowledge_notes;"
                ).fetchall()
    except (sqlite3.Error, OSError, ValueError, SchemaDowngradeError) as exc:
        _LOGGER.debug("Falha defensiva ao ler knowledge_notes em '%s': %s", workspace, exc)
        append_diagnostic_log("gate_telemetry", f"Falha ao ler knowledge_notes em '{workspace}': {exc}")
        return None
    return [dict(row) for row in rows]


def _safe_note_globs(workspace: str | Path, item: dict[str, Any]) -> list[str] | None:
    try:
        return normalize_path_globs(item.get("path_globs"))
    except ValueError as exc:
        note_id = str(item.get("id") or "").strip() or "<sem-id>"
        append_diagnostic_log(
            "gate_telemetry",
            f"Ignorando knowledge_note '{note_id}' em '{workspace}' com path_globs inválido: {exc}",
        )
        return None


def read_top_knowledge_notes(workspace: str | Path, limit: int = 8) -> list[dict[str, Any]]:
    """Lê notas globais ativas em modo RO sem criar banco; retorna [] se não houver store ou tabela."""
    if limit <= 0:
        return []
    rows = _fetch_knowledge_notes_ro(workspace, scoped_only=False)
    if rows is None:
        return []
    items: list[dict[str, Any]] = []
    for item in rows:
        globs = _safe_note_globs(workspace, item)
        if globs is not None and not globs:
            items.append(item)
    return sorted(items, key=_note_sort_key)[:limit]


def read_scoped_knowledge_notes(workspace: str | Path) -> list[dict[str, Any]]:
    """Lê notas escopadas por path_globs em modo RO com cache WAL-safe; retorna [] se ausentes."""
    if not _has_existing_store(workspace):
        return []
    key = _scoped_cache_key(workspace)
    cached = _SCOPED_NOTES_CACHE.get(key)
    if cached is not None:
        return [dict(item) for item in cached]
    rows = _fetch_knowledge_notes_ro(workspace, scoped_only=True)
    if rows is None:
        return []
    items: list[dict[str, Any]] = []
    for item in rows:
        globs = _safe_note_globs(workspace, item)
        if globs:
            items.append(item)
    ordered = sorted(items, key=_note_sort_key)
    if len(_SCOPED_NOTES_CACHE) >= _SCOPED_NOTES_CACHE_MAX:
        _SCOPED_NOTES_CACHE.clear()
    _SCOPED_NOTES_CACHE[key] = ordered
    return [dict(item) for item in ordered]


def record_gate_telemetry_hit(
    workspace: str | Path,
    gate_stage: str,
    rule_code: str,
    outcome: str = "blocked",
) -> bool:
    """Incrementa atomicamente hit_count em gate_telemetry somente quando o store de projeto já existe."""
    if not _has_existing_store(workspace):
        return False
    stage = str(gate_stage or "").strip()
    rule = str(rule_code or "").strip()
    norm_outcome = str(outcome or "blocked").strip() or "blocked"
    if not stage or not rule:
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = ProjectDbCoreAdapter.connect_rw(workspace)
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            "INSERT INTO gate_telemetry (gate_stage, rule_code, outcome, hit_count) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(gate_stage, rule_code, outcome) DO UPDATE SET hit_count = hit_count + 1;",
            (stage, rule, norm_outcome),
        )
        conn.execute("COMMIT;")
        # why: telemetria de hook grava apenas em SQLite WAL para evitar re-dump síncrono de .agents/project.sql em todo bloqueio
        return True
    except SchemaDowngradeError as exc:
        if conn is not None and conn.in_transaction:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error as rb_exc:
                _LOGGER.debug("Rollback defensivo falhou em gate_telemetry: %s", rb_exc)
        _LOGGER.warning("gate_telemetry bloqueado por anti-downgrade em '%s': %s", workspace, exc)
        append_diagnostic_log("gate_telemetry", f"gate_telemetry bloqueado por anti-downgrade em '{workspace}': {exc}")
        return False
    except (sqlite3.Error, OSError, TimeoutError, ValueError) as exc:
        if conn is not None and conn.in_transaction:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error as rb_exc:
                _LOGGER.debug("Rollback defensivo falhou em gate_telemetry: %s", rb_exc)
        _LOGGER.debug("Falha defensiva ao gravar gate_telemetry em '%s': %s", workspace, exc)
        return False
    finally:
        if conn is not None:
            conn.close()


def read_gate_telemetry_summary(workspace: str | Path, top_limit: int = 8) -> dict[str, Any]:
    """Lê contadores agregados de gate_telemetry em modo RO sem efeitos colaterais em disco."""
    if not _has_existing_store(workspace):
        return summarize_gate_telemetry([], top_limit=top_limit)
    try:
        with closing(ProjectDbCoreAdapter.connect_ro(workspace)) as conn:
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT gate_stage, rule_code, outcome, hit_count FROM gate_telemetry;"
                ).fetchall()
            ]
    except SchemaDowngradeError as exc:
        _LOGGER.warning("Leitura de gate_telemetry bloqueada por anti-downgrade em '%s': %s", workspace, exc)
        append_diagnostic_log("gate_telemetry", f"Leitura de gate_telemetry bloqueada por anti-downgrade em '{workspace}': {exc}")
        return summarize_gate_telemetry([], top_limit=top_limit)
    except (sqlite3.Error, OSError, ValueError) as exc:
        _LOGGER.debug("Falha defensiva ao ler gate_telemetry em '%s': %s", workspace, exc)
        return summarize_gate_telemetry([], top_limit=top_limit)
    return summarize_gate_telemetry(rows, top_limit=top_limit)


def _count_auto_checkpoints_ro(workspace: str | Path) -> int:
    """Conta checkpoints auto-session em modo RO sem disparar subprocesso fora de Git."""
    try:
        if not has_git_marker(workspace):
            return 0
        refs = list_checkpoint_refs(str(workspace))
    except Exception as exc:
        _LOGGER.debug("Falha defensiva ao contar auto-checkpoints em '%s': %s", workspace, exc)
        append_diagnostic_log("gate_telemetry", f"Falha ao contar auto-checkpoints em '{workspace}': {exc}")
        return 0
    return sum(1 for item in refs if str(item.get("label") or "") == AUTO_SESSION_LABEL)


def read_efficacy_telemetry_summary(workspace: str | Path) -> dict[str, Any]:
    """Lê review_audits, reachability_gaps, gate_telemetry e knowledge_notes em 1 conexão RO e sumariza eficácia."""
    auto_cp_count = _count_auto_checkpoints_ro(workspace)
    if not _has_existing_store(workspace):
        return summarize_efficacy_telemetry([], [], [], note_rows=[], auto_checkpoints_count=auto_cp_count)
    try:
        with closing(ProjectDbCoreAdapter.connect_ro(workspace)) as conn:
            review_rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, spec_id, reviewer_role, verdict, created_at FROM review_audits;"
                ).fetchall()
            ]
            gap_rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, blocking, status FROM reachability_gaps;"
                ).fetchall()
            ]
            gate_rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT gate_stage, rule_code, outcome, hit_count FROM gate_telemetry;"
                ).fetchall()
            ]
            try:
                note_rows = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT id, path_globs FROM knowledge_notes;"
                    ).fetchall()
                ]
            except sqlite3.OperationalError as exc:
                if "path_globs" not in str(exc).lower():
                    raise
                note_rows = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT id, '[]' AS path_globs FROM knowledge_notes;"
                    ).fetchall()
                ]
    except (sqlite3.Error, OSError, ValueError, SchemaDowngradeError) as exc:
        _LOGGER.debug("Falha defensiva ao ler efficacy_telemetry em '%s': %s", workspace, exc)
        append_diagnostic_log("gate_telemetry", f"Falha ao ler efficacy_telemetry em '{workspace}': {exc}")
        return summarize_efficacy_telemetry([], [], [], note_rows=[], auto_checkpoints_count=auto_cp_count)
    return summarize_efficacy_telemetry(
        review_rows,
        gap_rows,
        gate_rows,
        note_rows=note_rows,
        auto_checkpoints_count=auto_cp_count,
    )

# Role: adapter
"""Adaptador SQLite para leitura de knowledge_notes e registro/resumo de telemetria de gates."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.policies.gate_telemetry_policy import summarize_gate_telemetry
from suite.policies.memory_notes_policy import _note_sort_key

_LOGGER = logging.getLogger(__name__)


def _has_existing_store(workspace: str | Path) -> bool:
    return ProjectDbCoreAdapter.has_project_store(workspace)


def read_top_knowledge_notes(workspace: str | Path, limit: int = 8) -> list[dict[str, Any]]:
    """Lê notas ativas em modo RO sem criar banco; retorna [] se não houver store ou tabela."""
    if limit <= 0 or not _has_existing_store(workspace):
        return []
    try:
        with closing(ProjectDbCoreAdapter.connect_ro(workspace)) as conn:
            rows = conn.execute(
                "SELECT id, kind, priority, topic, body, updated_at FROM knowledge_notes;"
            ).fetchall()
    except (sqlite3.Error, OSError, ValueError) as exc:
        _LOGGER.debug("Falha defensiva ao ler knowledge_notes em '%s': %s", workspace, exc)
        return []
    items = [dict(row) for row in rows]
    return sorted(items, key=_note_sort_key)[:limit]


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
        ProjectDbCoreAdapter.export_deterministic_sql(workspace, conn=conn)
        return True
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
    except (sqlite3.Error, OSError, ValueError) as exc:
        _LOGGER.debug("Falha defensiva ao ler gate_telemetry em '%s': %s", workspace, exc)
        return summarize_gate_telemetry([], top_limit=top_limit)
    return summarize_gate_telemetry(rows, top_limit=top_limit)

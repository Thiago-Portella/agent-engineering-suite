# Role: adapter
"""Testes determinísticos da Spec 0036 (c0036-06): persistência de context_files e reference_files em tasks."""

from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from suite.adapters.project_db_core_adapter import (
    ProjectDbCoreAdapter,
    _ensure_missing_schema_columns,
)
from suite.adapters.project_db_tasks_adapter import ProjectDbTasksAdapter, _decode_context_list
from suite.policies.project_schema_ddl import (
    DUMP_TABLE_ORDER,
    PROJECT_DB_USER_VERSION,
    PROJECT_SCHEMA_COLUMN_MIGRATIONS,
    PROJECT_SCHEMA_SQL,
)
from suite.services.project_db_service import project_init
from suite.services.task_workspace_service import tasks_complete, tasks_ready, tasks_status

_LEGACY_TASKS_DDL = """CREATE TABLE IF NOT EXISTS tasks (
    feature TEXT NOT NULL,
    subtask_id TEXT NOT NULL,
    title TEXT NOT NULL,
    role TEXT NOT NULL,
    target_files TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',
    summary TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (feature, subtask_id)
);"""


def _build_legacy_v13_schema_sql() -> str:
    return re.sub(
        r"CREATE TABLE IF NOT EXISTS tasks \(.*?\);",
        _LEGACY_TASKS_DDL,
        PROJECT_SCHEMA_SQL,
        count=1,
        flags=re.DOTALL,
    )


def test_user_version_13_preserved_and_ddl_declares_context_columns(
    tmp_path: Path, isolated_plugin_data: Path
) -> None:
    assert isolated_plugin_data.is_dir()
    assert PROJECT_DB_USER_VERSION == 14
    assert "context_files TEXT NOT NULL DEFAULT '[]'" in PROJECT_SCHEMA_SQL
    assert "reference_files TEXT NOT NULL DEFAULT '[]'" in PROJECT_SCHEMA_SQL

    migrated_pairs = {(tbl, col) for tbl, col, _ in PROJECT_SCHEMA_COLUMN_MIGRATIONS}
    assert ("tasks", "context_files") in migrated_pairs
    assert ("tasks", "reference_files") in migrated_pairs

    tasks_dump = next(entry for entry in DUMP_TABLE_ORDER if entry[0] == "tasks")
    assert "context_files" in tasks_dump[1]
    assert "reference_files" in tasks_dump[1]

    ws = tmp_path / "ws_v14"
    ws.mkdir()
    assert project_init(str(ws), name="v14-check", stack="python")["ok"] is True

    with closing(ProjectDbCoreAdapter.connect_ro(ws)) as conn:
        user_ver = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        cols = {str(r[1]): str(r[4]) for r in conn.execute("PRAGMA table_info(tasks);").fetchall()}
    assert user_ver == 14
    assert cols["context_files"] == "'[]'"
    assert cols["reference_files"] == "'[]'"

    header = ProjectDbCoreAdapter.project_sql_path(ws).read_text(encoding="utf-8").splitlines()[0]
    assert "user_version=14" in header


def test_roundtrip_tasks_status_save_and_tasks_ready_schema_v2_and_strings(tmp_path: Path) -> None:
    ws = tmp_path / "ws_rt"
    ws.mkdir()
    assert project_init(str(ws), name="rt-proj", stack="python")["ok"] is True

    ctx_v2 = [
        {"path": "src/suite/policies/project_schema_ddl.py", "lines": "99-115", "reason": "DDL d'água — política pura"},
        {"path": "src/suite/adapters/project_db_tasks_adapter.py", "lines": "18-60", "reason": "Upsert e leitura"},
    ]
    ref_v2 = [
        {"path": "src/suite/policies/task_schema_policy.py", "lines": "46-92", "reason": "Contrato Schema v2"},
    ]
    subtasks_v2 = [
        {
            "id": "t01",
            "title": "Persistir contexto",
            "suggested_agent": "coder",
            "files": ["src/a.py"],
            "context_files": ctx_v2,
            "reference_files": ref_v2,
            "depends_on": [],
        },
        {
            "id": "t02",
            "title": "Legado sem contexto",
            "suggested_agent": "test-engineer",
            "files": ["tests/test_a.py"],
            "depends_on": ["t01"],
        },
    ]

    saved = tasks_status(str(ws), "feat-v2", save_tasks=subtasks_v2)
    assert saved["ok"] is True
    assert saved["persisted"] is True
    assert saved["upserted_count"] == 2
    assert saved["schema_errors"] == []

    ready = tasks_ready(str(ws), "feat-v2", max_parallel=4)
    assert ready["ok"] is True
    assert len(ready["batch"]) == 1
    first = ready["batch"][0]
    assert first["id"] == "t01"
    assert first["context_files"] == ctx_v2
    assert first["reference_files"] == ref_v2

    sql_dump = ProjectDbCoreAdapter.project_sql_path(ws).read_text(encoding="utf-8")
    assert "context_files, reference_files" in sql_dump
    assert "DDL d''água — política pura" in sql_dump
    assert "Contrato Schema v2" in sql_dump

    # Completar t01 preserva context_files/reference_files e libera t02 com default []
    assert tasks_complete(str(ws), "feat-v2", "t01", "ok")["ok"] is True
    adapter = ProjectDbTasksAdapter()
    after_done = {s["id"]: s for s in adapter.read_feature_tasks(ws, "feat-v2")["subtasks"]}
    assert after_done["t01"]["context_files"] == ctx_v2
    assert after_done["t01"]["reference_files"] == ref_v2
    assert after_done["t02"]["context_files"] == []
    assert after_done["t02"]["reference_files"] == []

    ready_next = tasks_ready(str(ws), "feat-v2", max_parallel=4)
    assert ready_next["ok"] is True
    assert ready_next["batch"][0]["id"] == "t02"
    assert ready_next["batch"][0]["context_files"] == []
    assert ready_next["batch"][0]["reference_files"] == []

    # ON CONFLICT DO UPDATE atualiza context_files e reference_files existentes
    updated_ctx = [{"path": "src/updated.py", "lines": "1-10", "reason": "Atualizado"}]
    updated_ref = [{"path": "docs/ref.md", "lines": "5", "reason": "Nova ref"}]
    assert tasks_status(
        str(ws),
        "feat-v2",
        save_tasks=[{
            "id": "t02",
            "title": "Legado atualizado",
            "suggested_agent": "test-engineer",
            "files": ["tests/test_a.py"],
            "context_files": updated_ctx,
            "reference_files": updated_ref,
            "depends_on": ["t01"],
        }],
    )["ok"] is True
    ready_updated = tasks_ready(str(ws), "feat-v2", max_parallel=4)
    assert ready_updated["ok"] is True
    assert ready_updated["batch"][0]["context_files"] == updated_ctx
    assert ready_updated["batch"][0]["reference_files"] == updated_ref

    # Listas de strings também são persistidas, deduplicadas e exportadas fielmente
    str_save = tasks_status(
        str(ws),
        "feat-str",
        save_tasks=[{
            "id": "s01",
            "title": "Strings simples",
            "suggested_agent": "coder",
            "files": ["src/s.py"],
            "context_files": [" src/ctx_a.py ", "src/ctx_a.py", "   ", "src/ctx_b.py"],
            "reference_files": ["docs/ref_a.md", "docs/ref_a.md"],
            "depends_on": [],
        }],
    )
    assert str_save["persisted"] is True
    assert str_save["upserted_count"] == 1
    assert str_save["ok"] is False  # Schema v2 rejeita strings puras na camada de política
    str_read = adapter.read_feature_tasks(ws, "feat-str")["subtasks"][0]
    assert str_read["context_files"] == ["src/ctx_a.py", "src/ctx_b.py"]
    assert str_read["reference_files"] == ["docs/ref_a.md"]
    sql_after_str = ProjectDbCoreAdapter.project_sql_path(ws).read_text(encoding="utf-8")
    assert '["src/ctx_a.py", "src/ctx_b.py"]' in sql_after_str
    assert '["docs/ref_a.md"]' in sql_after_str
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True


def test_idempotent_migration_of_legacy_v13_db_without_sql_and_error_guards(
    tmp_path: Path, isolated_plugin_data: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_legacy_v13"
    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.executescript(_build_legacy_v13_schema_sql())
        conn.execute(
            "INSERT INTO tasks (feature, subtask_id, title, role, target_files, status, summary, updated_at) "
            "VALUES ('legacy-f', 'old-01', 'Tarefa antiga', 'coder', '[\"src/old.py\"]', 'pending', '', '2026-01-01T00:00:00Z');"
        )
        conn.execute("PRAGMA user_version = 13;")
        conn.commit()

    assert db_path.is_file() and not sql_path.exists()
    with closing(sqlite3.connect(str(db_path))) as conn:
        old_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(tasks);").fetchall()}
    assert "context_files" not in old_cols and "reference_files" not in old_cols

    # Leitura RO antes de qualquer escrita funciona sem falhar e sem criar project.sql
    adapter = ProjectDbTasksAdapter()
    ro_before = adapter.read_feature_tasks(ws, "legacy-f")
    assert not sql_path.exists()
    assert ro_before["subtasks"][0]["id"] == "old-01"
    assert ro_before["subtasks"][0]["context_files"] == []
    assert ro_before["subtasks"][0]["reference_files"] == []
    assert tasks_ready(str(ws), "legacy-f")["ok"] is True

    # Escrita em banco v13 sem project.sql executa ALTER TABLE automático migrando user_version para 14
    new_ctx = [{"path": "src/new_ctx.py", "lines": "1-20", "reason": "Contexto novo"}]
    new_ref = [{"path": "src/new_ref.py", "lines": "10", "reason": "Referência nova"}]
    saved = tasks_status(
        str(ws),
        "legacy-f",
        save_tasks=[{
            "id": "new-02",
            "title": "Tarefa nova",
            "suggested_agent": "coder",
            "files": ["src/new.py"],
            "context_files": new_ctx,
            "reference_files": new_ref,
            "depends_on": [],
        }],
    )
    assert saved["ok"] is True and saved["persisted"] is True

    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 14
        migrated_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(tasks);").fetchall()}
        assert {"context_files", "reference_files"}.issubset(migrated_cols)
        # Segunda execução é estritamente idempotente (nenhuma migração pendente)
        assert _ensure_missing_schema_columns(conn) is False

    by_id = {s["id"]: s for s in adapter.read_feature_tasks(ws, "legacy-f")["subtasks"]}
    assert by_id["old-01"]["context_files"] == []
    assert by_id["old-01"]["reference_files"] == []
    assert by_id["new-02"]["context_files"] == new_ctx
    assert by_id["new-02"]["reference_files"] == new_ref

    ready = tasks_ready(str(ws), "legacy-f", max_parallel=4)
    assert ready["ok"] is True
    ready_by_id = {s["id"]: s for s in ready["batch"]}
    assert ready_by_id["old-01"]["context_files"] == []
    assert ready_by_id["new-02"]["context_files"] == new_ctx
    assert ready_by_id["new-02"]["reference_files"] == new_ref

    # Banco vazio sem tabelas não falha em _ensure_missing_schema_columns; banco legado retorna True e depois False
    with closing(sqlite3.connect(":memory:")) as mem:
        assert _ensure_missing_schema_columns(mem) is False
        mem.executescript(_build_legacy_v13_schema_sql())
        assert _ensure_missing_schema_columns(mem) is True
        assert _ensure_missing_schema_columns(mem) is False

    # Validação fail-closed em upsert para tipos inválidos e decode defensivo para valores vazios/mistos
    with pytest.raises(ValueError, match="context_files"):
        adapter.upsert_feature_tasks(ws, "legacy-f", [{"id": "bad-1", "context_files": "nao-e-lista"}])
    with pytest.raises(ValueError, match="reference_files"):
        adapter.upsert_feature_tasks(ws, "legacy-f", [{"id": "bad-2", "reference_files": [123]}])
    assert _decode_context_list(None, "context_files", "old-01") == []
    assert _decode_context_list("   ", "reference_files", "old-01") == []
    assert _decode_context_list('["  ", "src/ok.py", 99, {"path": "a.py"}]', "context_files", "old-01") == [
        "src/ok.py",
        {"path": "a.py"},
    ]

    # Fallback seguro para JSON corrompido ou não-lista já gravado no banco
    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        conn.execute(
            "UPDATE tasks SET context_files = ?, reference_files = ? WHERE feature = 'legacy-f' AND subtask_id = 'old-01';",
            ("{corrompido", '{"nao": "lista"}'),
        )
        conn.commit()
    with caplog.at_level(logging.WARNING):
        corrupted = {s["id"]: s for s in adapter.read_feature_tasks(ws, "legacy-f")["subtasks"]}
    assert corrupted["old-01"]["context_files"] == []
    assert corrupted["old-01"]["reference_files"] == []
    assert any("context_files" in rec.message for rec in caplog.records)
    assert any("reference_files" in rec.message for rec in caplog.records)


def test_rebuild_from_project_sql_preserves_context_and_supports_legacy_sql(
    tmp_path: Path, isolated_plugin_data: Path
) -> None:
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_rebuild_ctx"
    ws.mkdir()
    assert project_init(str(ws), name="rebuild-ctx", stack="python")["ok"] is True

    ctx_v2 = [{"path": "src/a.py", "lines": "1-15", "reason": "Regra d'água"}]
    ref_v2 = [{"path": "src/b.py", "lines": "20-30", "reason": "Referência útil"}]
    assert tasks_status(
        str(ws),
        "feat-rb",
        save_tasks=[{
            "id": "r01",
            "title": "Rebuild v2",
            "suggested_agent": "coder",
            "files": ["src/out.py"],
            "context_files": ctx_v2,
            "reference_files": ref_v2,
            "depends_on": [],
        }],
    )["ok"] is True

    adapter = ProjectDbTasksAdapter()
    adapter.upsert_feature_tasks(
        ws,
        "feat-rb-str",
        [{
            "id": "r02",
            "title": "Rebuild strings",
            "suggested_agent": "coder",
            "files": ["src/out2.py"],
            "context_files": ["src/plain.py"],
            "reference_files": ["docs/plain.md"],
        }],
    )

    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws)
    original_dump = sql_path.read_bytes()

    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        candidate.unlink(missing_ok=True)
    assert not db_path.exists()

    # Leitura RO em memória a partir de project.sql antes do rebuild em disco
    ready_mem = tasks_ready(str(ws), "feat-rb", max_parallel=4)
    assert not db_path.exists()
    assert ready_mem["ok"] is True
    assert ready_mem["batch"][0]["context_files"] == ctx_v2
    assert ready_mem["batch"][0]["reference_files"] == ref_v2

    # Rebuild completo em disco preserva exatamente dicts Schema v2 e listas de strings
    assert ProjectDbCoreAdapter.ensure_db(ws) == db_path and db_path.is_file()
    ready_rebuilt = tasks_ready(str(ws), "feat-rb", max_parallel=4)
    assert ready_rebuilt["ok"] is True
    assert ready_rebuilt["batch"][0]["context_files"] == ctx_v2
    assert ready_rebuilt["batch"][0]["reference_files"] == ref_v2

    str_rebuilt = adapter.read_feature_tasks(ws, "feat-rb-str")["subtasks"][0]
    assert str_rebuilt["context_files"] == ["src/plain.py"]
    assert str_rebuilt["reference_files"] == ["docs/plain.md"]

    ProjectDbCoreAdapter.export_deterministic_sql(ws)
    assert sql_path.read_bytes() == original_dump
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True

    # Rebuild a partir de project.sql legado (INSERT INTO tasks sem context_files/reference_files)
    ws_leg_sql = tmp_path / "ws_legacy_sql"
    leg_sql_path = ProjectDbCoreAdapter.project_sql_path(ws_leg_sql)
    leg_sql_path.parent.mkdir(parents=True, exist_ok=True)
    leg_sql_path.write_text(
        "-- agent-engineering-suite project store (schema_version=1, user_version=13)\n"
        "BEGIN TRANSACTION;\n"
        "INSERT INTO tasks (feature, subtask_id, title, role, target_files, status, summary, updated_at) "
        "VALUES ('leg-sql', 't1', 'Legado SQL', 'coder', '[\"src/x.py\"]', 'pending', '', '2026-01-01T00:00:00Z');\n"
        "COMMIT;\n",
        encoding="utf-8",
        newline="\n",
    )
    ProjectDbCoreAdapter.ensure_db(ws_leg_sql)
    leg_ready = tasks_ready(str(ws_leg_sql), "leg-sql", max_parallel=4)
    assert leg_ready["ok"] is True
    assert leg_ready["batch"][0]["context_files"] == []
    assert leg_ready["batch"][0]["reference_files"] == []

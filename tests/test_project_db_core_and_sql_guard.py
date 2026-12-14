# Role: adapter
"""Testes do núcleo SQLite (.agents/project.db), dump .agents/project.sql e guarda SQL somente-leitura."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.policies.project_sql_policy import (
    MAX_READONLY_SQL_LENGTH,
    VALID_VISION_STATUSES,
    validate_decision_mutation,
    validate_enum,
    validate_non_empty,
    validate_readonly_sql,
)
from suite.services.project_db_service import project_init, project_query, project_upsert_vision

ALLOWED_SQL_CASES = [
    "SELECT 1", "SELECT * FROM specs WHERE status = ?;",
    "WITH active AS (SELECT id FROM specs) SELECT id FROM active",
    "EXPLAIN QUERY PLAN SELECT * FROM specs",
    "EXPLAIN QUERY PLAN WITH s AS (SELECT id FROM specs) SELECT * FROM s",
    "PRAGMA table_info(specs)", "PRAGMA foreign_key_list(acceptance_criteria)",
    "PRAGMA integrity_check", "PRAGMA foreign_key_check;",
    "SELECT 'DROP TABLE specs; DELETE FROM vision_items' AS literal_safe",
    "SELECT 'it''s UPDATE safe' FROM project_meta",
    'SELECT "a--b", "x/*y*/", "delete", [delete], [c--d], [e/*f*/] FROM specs',
    'SELECT "a""b--c" FROM specs',
]

BLOCKED_SQL_CASES = [
    "", "   \t\n  ", "-- apenas comentário", "/* apenas bloco */",
    "SELECT 'literal nao fechado", "/* comentario nao fechado SELECT 1",
    'SELECT "ident nao fechado FROM specs', "SELECT [colchete nao fechado FROM specs",
    'SELECT "a--b" FROM specs; DELETE FROM specs', "SELECT [delete] FROM specs; DROP TABLE specs",
    "INSERT INTO project_meta(key, value, updated_at) VALUES ('a', 'b', '2026-01-01')",
    "UPDATE project_meta SET value = 'x'", "DELETE FROM project_meta", "DROP TABLE specs",
    "ALTER TABLE specs ADD COLUMN x TEXT", "CREATE TABLE evil (id TEXT)",
    "REPLACE INTO project_meta(key, value, updated_at) VALUES ('a', 'b', '2026-01-01')",
    "ATTACH DATABASE ':memory:' AS aux", "DETACH DATABASE main", "VACUUM", "REINDEX",
    "SELECT 1; DROP TABLE specs", "SELECT 1; SELECT 2", "PRAGMA writable_schema=ON",
    "PRAGMA journal_mode=DELETE", "PRAGMA user_version", "PRAGMA table_info(specs) = 1",
    "EXPLAIN SELECT 1", "SELECT /* ok */ 1 /* comment */ ; -- sneak\nDELETE FROM specs",
    "/* sneak */ DELETE FROM specs", "-- sneak\nDROP TABLE specs",
    "WITH cte AS (SELECT 1) DELETE FROM specs",
]


@pytest.mark.parametrize("sql", ALLOWED_SQL_CASES)
def test_validate_readonly_sql_allows_safe_queries(sql: str) -> None:
    ok, cleaned = validate_readonly_sql(sql)
    assert ok is True
    assert cleaned != ""
    assert not cleaned.endswith(";")


@pytest.mark.parametrize("sql", BLOCKED_SQL_CASES)
def test_validate_readonly_sql_blocks_mutations_and_injection(sql: str) -> None:
    ok, reason = validate_readonly_sql(sql)
    assert ok is False
    assert isinstance(reason, str) and len(reason) > 0


def test_validate_readonly_sql_boundary_lengths_and_types() -> None:
    ok_non_str, err_non_str = validate_readonly_sql(123)  # type: ignore[arg-type]  # testa rejeição de entrada não-string em runtime
    assert ok_non_str is False
    assert "string" in err_non_str.lower()

    exact_sql = "SELECT '" + ("a" * (MAX_READONLY_SQL_LENGTH - 9)) + "'"
    assert len(exact_sql) == MAX_READONLY_SQL_LENGTH
    ok_exact, _ = validate_readonly_sql(exact_sql)
    assert ok_exact is True

    over_sql = "SELECT '" + ("a" * (MAX_READONLY_SQL_LENGTH - 8)) + "'"
    assert len(over_sql) == MAX_READONLY_SQL_LENGTH + 1
    ok_over, err_over = validate_readonly_sql(over_sql)
    assert ok_over is False
    assert str(MAX_READONLY_SQL_LENGTH) in err_over


def test_validate_readonly_sql_exact_cleaning_and_unclosed_labels() -> None:
    ok_sub, clean_sub = validate_readonly_sql("SELECT 5 - 2 -- descarta\n+ 1 FROM specs")
    assert ok_sub is True and clean_sub == "SELECT 5 - 2  \n+ 1 FROM specs"
    ok_brk, clean_brk = validate_readonly_sql("SELECT ']', [delete], [c--d] FROM specs")
    assert ok_brk is True and clean_brk == "SELECT ']', [delete], [c--d] FROM specs"
    ok_adj, clean_adj = validate_readonly_sql("SELECT [a][b] FROM specs")
    assert ok_adj is True and clean_adj == "SELECT [a][b] FROM specs"
    ok_end, clean_end = validate_readonly_sql("SELECT '', 'fim'")
    assert ok_end is True and clean_end == "SELECT '', 'fim'"
    ok_esc, clean_esc = validate_readonly_sql('SELECT \'a\'\'b\', "x""y" FROM specs')
    assert ok_esc is True and clean_esc == 'SELECT \'a\'\'b\', "x""y" FROM specs'
    ok_s, err_s = validate_readonly_sql("SELECT 'aberto")
    ok_d, err_d = validate_readonly_sql('SELECT "aberto')
    ok_b, err_b = validate_readonly_sql("SELECT [aberto")
    assert ok_s is False and "literal de string" in err_s
    assert ok_d is False and "aspas duplas" in err_d
    assert ok_b is False and "colchetes" in err_b



def test_policy_helpers_enum_non_empty_and_decision_lock() -> None:
    assert validate_enum("  live ", VALID_VISION_STATUSES, "status") == "live"
    with pytest.raises(ValueError, match="status"):
        validate_enum("invalido", VALID_VISION_STATUSES, "status")
    with pytest.raises(ValueError, match="string"):
        validate_enum(None, VALID_VISION_STATUSES, "status")  # type: ignore[arg-type]  # testa rejeição de None em runtime

    assert validate_non_empty("  ok  ", "campo") == "ok"
    with pytest.raises(ValueError, match="vazio"):
        validate_non_empty("   ", "campo")
    with pytest.raises(ValueError, match="string"):
        validate_non_empty(42, "campo")  # type: ignore[arg-type]  # testa rejeição de inteiro em runtime

    assert validate_decision_mutation(None, False)[0] is True
    assert validate_decision_mutation("superseded", False)[0] is True
    assert validate_decision_mutation("decided", True)[0] is True
    allowed, msg = validate_decision_mutation("decided", False)
    assert allowed is False
    assert "approved_by_human=True" in msg


@given(
    forbidden=st.sampled_from(["INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "REPLACE", "ATTACH", "VACUUM"]),
    suffix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_ ", min_size=1, max_size=24),
)
def test_property_forbidden_keywords_outside_literals_always_rejected(forbidden: str, suffix: str) -> None:
    ok, _ = validate_readonly_sql(f"SELECT 1 {forbidden} {suffix}")
    assert ok is False


@given(approved=st.booleans(), existing=st.sampled_from([None, "decided", "superseded"]))
def test_property_decision_mutation_invariant(existing: str | None, approved: bool) -> None:
    ok, _ = validate_decision_mutation(existing, approved)
    expected = not (existing == "decided" and not approved)
    assert ok is expected


def test_project_init_wal_fk_and_deterministic_dump(tmp_path: Path, isolated_plugin_data: Path) -> None:
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_core"
    ws.mkdir()
    res = project_init(
        str(ws), name="demo-proj", stack="python", verify_cmd="pytest -q", summary="Projeto determinístico"
    )
    assert res["ok"] is True
    assert res["integrity"]["ok"] is True
    assert res["meta_updated"]["name"] == "demo-proj"

    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws)
    assert db_path.is_file()
    assert sql_path.is_file()

    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        fk_on = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
    assert mode == "wal"
    assert fk_on == 1

    dump_first = sql_path.read_bytes()
    ProjectDbCoreAdapter.export_deterministic_sql(ws)
    dump_second = sql_path.read_bytes()
    assert dump_first == dump_second
    assert b"BEGIN TRANSACTION;" in dump_first
    assert b"COMMIT;" in dump_first


def test_rebuild_db_automatically_from_sql_after_db_deletion(tmp_path: Path) -> None:
    ws = tmp_path / "ws_rebuild"
    ws.mkdir()
    project_init(str(ws), name="rebuild-app", stack="python")
    project_upsert_vision(
        str(ws), item_id="vis-01", milestone="M1", domain="core",
        title="Persistência SQLite", description="Reconstrução fiel com apóstrofo d'água", status="live",
    )

    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws)
    before_dump = sql_path.read_bytes()

    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if candidate.exists():
            candidate.unlink()
    assert not db_path.exists()

    queried = project_query(
        str(ws), sql="SELECT id, milestone, title, description, status FROM vision_items WHERE id = ?", params=["vis-01"]
    )
    assert not db_path.exists()
    assert queried["ok"] is True
    assert queried["row_count"] == 1
    assert queried["rows"][0]["title"] == "Persistência SQLite"
    assert queried["rows"][0]["description"] == "Reconstrução fiel com apóstrofo d'água"

    rebuilt = ProjectDbCoreAdapter.ensure_db(ws)
    assert rebuilt == db_path and db_path.is_file()

    integrity = ProjectDbCoreAdapter.check_integrity(ws)
    assert integrity["ok"] is True
    assert integrity["integrity_check"] == ["ok"]
    assert integrity["foreign_key_check"] == []

    ProjectDbCoreAdapter.export_deterministic_sql(ws)
    assert sql_path.read_bytes() == before_dump


def test_project_query_params_limit_and_readonly_enforcement(tmp_path: Path) -> None:
    ws = tmp_path / "ws_query"
    ws.mkdir()
    project_init(str(ws), name="query-app")
    for idx in range(5):
        project_upsert_vision(
            str(ws), item_id=f"vis-{idx:02d}", milestone="M1", domain="core",
            title=f"Item {idx}", status="planned" if idx < 3 else "live",
        )

    filtered = project_query(
        str(ws), sql="SELECT id, status FROM vision_items WHERE status = ? ORDER BY id ASC",
        params=["planned"], limit=2,
    )
    assert filtered["ok"] is True
    assert filtered["columns"] == ["id", "status"]
    assert filtered["row_count"] == 2
    assert filtered["truncated"] is True
    assert [row["id"] for row in filtered["rows"]] == ["vis-00", "vis-01"]

    with pytest.raises(ValueError, match="proibida"):
        project_query(str(ws), sql="DELETE FROM vision_items")
    with pytest.raises(ValueError, match="limit inválido"):
        project_query(str(ws), sql="SELECT 1", limit=True)
    with pytest.raises(ValueError, match="Erro SQL"):
        project_query(str(ws), sql="SELECT * FROM tabela_inexistente")

    with closing(ProjectDbCoreAdapter.connect_ro(ws)) as conn:
        query_only = int(conn.execute("PRAGMA query_only;").fetchone()[0])
        assert query_only == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO project_meta(key, value, updated_at) VALUES ('k', 'v', '2026-01-01')")

# Role: adapter
"""Testes TDD da proteção contra sobrescrita de .agents/project.db quando sql_deferred está pendente."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

import pytest

from suite.adapters import project_db_core_adapter as core_adapter
from suite.adapters import project_schema_repair_adapter as repair_adapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.project_schema_repair_adapter import (
    SchemaDowngradeError,
    _sql_is_newer,
    compute_sql_sha256,
    ensure_schema_synced_with_repair,
    is_db_divergent_from_sql,
    read_applied_sql_sha256,
)
from suite.policies.project_schema_ddl import PROJECT_DB_USER_VERSION
from suite.services.project_db_service import (
    project_init,
    project_query,
    project_upsert_criterion,
    project_upsert_note,
    project_upsert_spec,
    project_upsert_vision,
)


def _git_run(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True)


def _remove_db_files(db_path: Path) -> None:
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        candidate.unlink(missing_ok=True)


def test_deferred_sql_protects_central_db_against_stale_sql_checkout_and_newer_mtime(
    fast_git_repo: Path, tmp_path: Path, isolated_plugin_data: Path
) -> None:
    """Escrita deferred em worktree protege .db central contra checkout velho + mtime futuro de project.sql."""
    assert isolated_plugin_data.is_dir()
    main_repo, wt = fast_git_repo, tmp_path / "wt_spec_w1"

    assert project_init(str(main_repo), name="deferred-proj", stack="python")["ok"] is True
    assert project_upsert_vision(str(main_repo), item_id="vis-w1", milestone="M1", domain="core", title="Visão W1")["ok"] is True
    assert project_upsert_spec(
        str(main_repo), spec_id="spec-w1", title="Spec W1", scope_kind="foundation_scope",
        domain_scope="core", vision_item_ids=["vis-w1"], status="active",
    )["ok"] is True
    assert project_upsert_criterion(
        str(main_repo), criterion_id="ac-1", spec_id="spec-w1", given_when_then="Given W1 When run Then ok", status="pending",
    )["ok"] is True

    db_path = ProjectDbCoreAdapter.project_db_path(main_repo)
    sql_path = ProjectDbCoreAdapter.project_sql_path(main_repo)
    sql_v1 = sql_path.read_text(encoding="utf-8")

    # Escrita extra no repo principal atualiza project.sql para sql_v2 e applied_sha = sha(sql_v2)
    assert project_upsert_note(str(main_repo), note_id="note-pre", kind="pattern", topic="Pre", body="Nota antes do worktree")["ok"] is True
    sql_v2 = sql_path.read_text(encoding="utf-8")
    assert sql_v2 != sql_v1
    assert read_applied_sql_sha256(db_path) == compute_sql_sha256(sql_path)

    _git_run(main_repo, "worktree", "add", "-b", "feat/spec-w1", str(wt), "HEAD")
    try:
        assert ProjectDbCoreAdapter.is_sql_export_deferred(wt) is True
        assert ProjectDbCoreAdapter.project_db_path(wt) == db_path

        crit_res = project_upsert_criterion(
            str(wt), criterion_id="ac-1", spec_id="spec-w1", given_when_then="Given W1 When run Then ok",
            status="verified_e2e", entry_point="src/w1.py", e2e_evidence="pytest w1 OK",
        )
        assert crit_res["ok"] is True and crit_res["sql_deferred"] is True and crit_res["sql_path"] == ""

        note_res = project_upsert_note(str(wt), note_id="note-wt", kind="pattern", topic="WT", body="Gravado em worktree")
        assert note_res["ok"] is True and note_res["sql_deferred"] is True and note_res["sql_path"] == ""
        assert repair_adapter.has_deferred_sql_pending(db_path) is True

        # Simula `git checkout -- .agents/project.sql` com conteúdo velho (sql_v1) e mtime no futuro
        sql_path.write_text(sql_v1, encoding="utf-8", newline="\n")
        future_ts = time.time() + 60.0
        os.utime(sql_path, (future_ts, future_ts))

        # connect_ro via project_query no repo principal lê o .db central e NÃO o .sql velho
        ac_rows = project_query(str(main_repo), sql="SELECT status, entry_point, e2e_evidence FROM acceptance_criteria WHERE id = 'ac-1'")["rows"]
        assert ac_rows == [{"status": "verified_e2e", "entry_point": "src/w1.py", "e2e_evidence": "pytest w1 OK"}]

        note_rows = project_query(str(main_repo), sql="SELECT id, body FROM knowledge_notes WHERE id IN ('note-pre', 'note-wt') ORDER BY id")["rows"]
        assert note_rows == [
            {"id": "note-pre", "body": "Nota antes do worktree"},
            {"id": "note-wt", "body": "Gravado em worktree"},
        ]
        assert is_db_divergent_from_sql(db_path, sql_path, PROJECT_DB_USER_VERSION) is False

        # Exportação no repo principal preserva .db, materializa no .sql e limpa marcador deferred
        assert ProjectDbCoreAdapter.export_deterministic_sql(main_repo) == sql_path
        assert repair_adapter.has_deferred_sql_pending(db_path) is False
        exported_sql = sql_path.read_text(encoding="utf-8")
        assert "'verified_e2e'" in exported_sql
        assert "'note-wt'" in exported_sql
        assert "'note-pre'" in exported_sql
        assert read_applied_sql_sha256(db_path) == compute_sql_sha256(sql_path)
        assert project_query(str(main_repo), sql="SELECT status FROM acceptance_criteria WHERE id = 'ac-1'")["rows"] == [{"status": "verified_e2e"}]

        # Sem deferred pendente, edição externa em project.sql (git pull) volta a reconstruir .db
        pulled_insert = (
            "INSERT INTO knowledge_notes (id, kind, priority, topic, body, path_globs, updated_at) "
            "VALUES ('note-pulled', 'pattern', 'medium', 'Pulled', 'Vindo do git pull', '[]', '2026-01-01T00:00:00Z');\n"
        )
        assert "\nCOMMIT;\n" in exported_sql
        sql_path.write_text(exported_sql.replace("\nCOMMIT;\n", f"\n{pulled_insert}COMMIT;\n", 1), encoding="utf-8", newline="\n")

        pulled_ro = project_query(str(main_repo), sql="SELECT body FROM knowledge_notes WHERE id = 'note-pulled'")["rows"]
        assert pulled_ro == [{"body": "Vindo do git pull"}]

        with closing(ProjectDbCoreAdapter.connect_rw(main_repo)) as conn:
            pulled_rw = conn.execute("SELECT body FROM knowledge_notes WHERE id = 'note-pulled'").fetchone()
            wt_rw = conn.execute("SELECT body FROM knowledge_notes WHERE id = 'note-wt'").fetchone()
            ac_rw = conn.execute("SELECT status FROM acceptance_criteria WHERE id = 'ac-1'").fetchone()
            assert pulled_rw is not None and pulled_rw["body"] == "Vindo do git pull"
            assert wt_rw is not None and wt_rw["body"] == "Gravado em worktree"
            assert ac_rw is not None and ac_rw["status"] == "verified_e2e"
            assert [tuple(r) for r in conn.execute("PRAGMA integrity_check;").fetchall()] == [("ok",)]
            assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
    finally:
        shutil.rmtree(wt, ignore_errors=True)


def test_connect_rw_from_secondary_worktree_marks_deferred_and_same_export_clears_it(
    fast_git_repo: Path, tmp_path: Path, isolated_plugin_data: Path
) -> None:
    """connect_rw em worktree secundário marca deferred e export com same == True no principal limpa o marcador."""
    assert isolated_plugin_data.is_dir()
    main_repo, wt = fast_git_repo, tmp_path / "wt_rw_only"

    assert project_init(str(main_repo), name="same-export", stack="python")["ok"] is True
    db_path = ProjectDbCoreAdapter.project_db_path(main_repo)
    sql_path = ProjectDbCoreAdapter.project_sql_path(main_repo)
    assert repair_adapter.has_deferred_sql_pending(db_path) is False

    _git_run(main_repo, "worktree", "add", "-b", "feat/wt-rw", str(wt), "HEAD")
    try:
        with closing(ProjectDbCoreAdapter.connect_rw(wt)) as conn:
            assert conn.execute("SELECT 1;").fetchone()[0] == 1
        assert repair_adapter.has_deferred_sql_pending(db_path) is True

        sql_before = sql_path.read_text(encoding="utf-8")
        ProjectDbCoreAdapter.export_deterministic_sql(main_repo)
        assert sql_path.read_text(encoding="utf-8") == sql_before
        assert repair_adapter.has_deferred_sql_pending(db_path) is False

        repair_adapter.clear_deferred_sql_pending(db_path)
        assert repair_adapter.has_deferred_sql_pending(db_path) is False
    finally:
        shutil.rmtree(wt, ignore_errors=True)


def test_sql_is_newer_respects_nonempty_wal_mtime_and_ignores_empty_wal(
    tmp_path: Path, isolated_plugin_data: Path
) -> None:
    """_sql_is_newer considera max(db_mtime, wal_mtime) quando project.db-wal tem st_size > 0 e ignora WAL vazio."""
    assert isolated_plugin_data.is_dir()
    agents_dir = tmp_path / "ws_wal" / ".agents"
    agents_dir.mkdir(parents=True)
    db_path, sql_path, wal_path = agents_dir / "project.db", agents_dir / "project.sql", agents_dir / "project.db-wal"

    now = time.time()
    db_path.write_bytes(b"sqlite-db")
    sql_path.write_text("-- sql\n", encoding="utf-8")
    os.utime(db_path, (now - 100.0, now - 100.0))
    os.utime(sql_path, (now + 10.0, now + 10.0))

    # WAL não-vazio mais novo que project.sql -> SQL NÃO é mais novo
    wal_path.write_bytes(b"wal-frame")
    os.utime(wal_path, (now + 30.0, now + 30.0))
    assert _sql_is_newer(db_path, sql_path) is False

    # WAL vazio mesmo com mtime futuro -> ignorado, SQL continua mais novo que db
    wal_path.write_bytes(b"")
    os.utime(wal_path, (now + 30.0, now + 30.0))
    assert _sql_is_newer(db_path, sql_path) is True

    # WAL não-vazio porém mais antigo que project.sql -> SQL é mais novo
    wal_path.write_bytes(b"wal-frame")
    os.utime(wal_path, (now - 50.0, now - 50.0))
    assert _sql_is_newer(db_path, sql_path) is True


def test_deferred_sql_still_allows_corruption_missing_db_force_rebuild_and_downgrade_guard(
    tmp_path: Path, isolated_plugin_data: Path
) -> None:
    """Com deferred ativo, force=True, .db corrompido, .db ausente e trava anti-downgrade seguem fail-closed."""
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_guards"
    ws.mkdir()
    assert project_init(str(ws), name="guards-proj", stack="python")["ok"] is True
    assert project_upsert_vision(str(ws), item_id="vis-g1", milestone="M1", domain="core", title="Guarda íntegra")["ok"] is True

    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws)

    # 1. force=True reconstrói a partir do .sql e limpa deferred
    repair_adapter.mark_deferred_sql_pending(db_path)
    assert repair_adapter.has_deferred_sql_pending(db_path) is True
    assert ensure_schema_synced_with_repair(db_path, sql_path, PROJECT_DB_USER_VERSION, force=True) is True
    assert repair_adapter.has_deferred_sql_pending(db_path) is False

    # 2. .db corrompido com deferred ativo -> divergente, repara e limpa deferred
    repair_adapter.mark_deferred_sql_pending(db_path)
    _remove_db_files(db_path)
    db_path.write_bytes(b"not-a-valid-sqlite-database-header")
    assert is_db_divergent_from_sql(db_path, sql_path, PROJECT_DB_USER_VERSION) is True
    assert ensure_schema_synced_with_repair(db_path, sql_path, PROJECT_DB_USER_VERSION) is True
    assert repair_adapter.has_deferred_sql_pending(db_path) is False
    with closing(sqlite3.connect(str(db_path))) as conn:
        assert conn.execute("PRAGMA integrity_check;").fetchall() == [("ok",)]
        assert conn.execute("SELECT title FROM vision_items WHERE id = 'vis-g1'").fetchone() == ("Guarda íntegra",)

    # 3. .db ausente com deferred ativo -> reconstrói e limpa deferred
    repair_adapter.mark_deferred_sql_pending(db_path)
    _remove_db_files(db_path)
    assert not db_path.exists()
    assert ensure_schema_synced_with_repair(db_path, sql_path, PROJECT_DB_USER_VERSION) is True
    assert db_path.is_file()
    assert repair_adapter.has_deferred_sql_pending(db_path) is False

    # 4. project.sql com user_version=99 e deferred ativo -> SchemaDowngradeError
    repair_adapter.mark_deferred_sql_pending(db_path)
    sql_path.write_text(
        "-- agent-engineering-suite project store (schema_version=1, user_version=99)\n"
        "BEGIN TRANSACTION;\nCOMMIT;\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(SchemaDowngradeError):
        is_db_divergent_from_sql(db_path, sql_path, PROJECT_DB_USER_VERSION)
    with pytest.raises(SchemaDowngradeError):
        ensure_schema_synced_with_repair(db_path, sql_path, PROJECT_DB_USER_VERSION)


def test_parallel_execution_skill_warns_against_git_checkout_project_sql() -> None:
    """skills/parallel-execution/SKILL.md alerta explicitamente contra git checkout -- .agents/project.sql."""
    skill_path = Path(__file__).resolve().parent.parent / "skills" / "parallel-execution" / "SKILL.md"
    content = skill_path.read_text(encoding="utf-8")
    low = content.lower()
    assert "git checkout -- .agents/project.sql" in content
    assert any(tok in low for tok in ("nunca", "proibido", "jamais", "não execute", "nao execute", "evite"))
    assert "project_sync_modules" in content


def test_sql_is_newer_handles_concurrent_wal_disappearance_without_false_positive(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Desaparecimento concorrente de -wal por checkpoint re-lê db_path.stat() sem cair em fallback True."""
    assert isolated_plugin_data.is_dir()
    agents_dir = tmp_path / "ws_wal_race" / ".agents"
    agents_dir.mkdir(parents=True)
    db_path, sql_path, wal_path = agents_dir / "project.db", agents_dir / "project.sql", agents_dir / "project.db-wal"

    now = time.time()
    db_path.write_bytes(b"sqlite-db")
    sql_path.write_text("-- sql\n", encoding="utf-8")
    os.utime(db_path, (now - 100.0, now - 100.0))
    os.utime(sql_path, (now + 10.0, now + 10.0))

    orig_stat = Path.stat
    db_stat_calls, wal_stat_calls = 0, 0

    def _racing_stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        nonlocal db_stat_calls, wal_stat_calls
        if self == wal_path:
            wal_stat_calls += 1
            os.utime(db_path, (now + 30.0, now + 30.0))
            raise FileNotFoundError(str(wal_path))
        if self == db_path:
            db_stat_calls += 1
        return orig_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", _racing_stat)
    assert _sql_is_newer(db_path, sql_path) is False
    assert wal_stat_calls == 1
    assert db_stat_calls == 2

    # Sem WAL e com db_path realmente mais antigo que project.sql -> continua retornando True
    monkeypatch.undo()
    os.utime(db_path, (now - 100.0, now - 100.0))
    assert not wal_path.exists()
    assert _sql_is_newer(db_path, sql_path) is True


def test_is_db_divergent_samples_deferred_once_preventing_cache_poisoning(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """is_db_divergent_from_sql amostra has_deferred_sql_pending uma única vez, impedindo envenenamento de cache."""
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_cache_race"
    ws.mkdir()
    assert project_init(str(ws), name="race-proj", stack="python")["ok"] is True

    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws)
    original_sql = sql_path.read_text(encoding="utf-8")
    extra_insert = (
        "INSERT INTO knowledge_notes (id, kind, priority, topic, body, path_globs, updated_at) "
        "VALUES ('note-race', 'pattern', 'medium', 'Race', 'Alterado fora', '[]', '2026-01-01T00:00:00Z');\n"
    )
    sql_path.write_text(original_sql.replace("\nCOMMIT;\n", f"\n{extra_insert}COMMIT;\n", 1), encoding="utf-8", newline="\n")
    assert read_applied_sql_sha256(db_path) != compute_sql_sha256(sql_path)

    repair_adapter._SYNC_CHECK_CACHE.clear()
    responses = iter([False, True])
    calls = 0

    def _flapping_deferred(_path: Path) -> bool:
        nonlocal calls
        calls += 1
        return next(responses)

    monkeypatch.setattr(repair_adapter, "has_deferred_sql_pending", _flapping_deferred)
    assert is_db_divergent_from_sql(db_path, sql_path, PROJECT_DB_USER_VERSION) is True
    assert calls == 1
    assert repair_adapter._SYNC_CHECK_CACHE == {}

    monkeypatch.setattr(repair_adapter, "has_deferred_sql_pending", lambda _p: False)
    assert is_db_divergent_from_sql(db_path, sql_path, PROJECT_DB_USER_VERSION) is True
    assert repair_adapter._SYNC_CHECK_CACHE == {}


def test_connect_rw_closes_sqlite_connection_if_mark_deferred_fails(
    fast_git_repo: Path, tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Falha em mark_deferred_sql_pending dentro de connect_rw fecha a conexão SQLite WAL antes de propagar erro."""
    assert isolated_plugin_data.is_dir()
    main_repo, wt = fast_git_repo, tmp_path / "wt_rw_fail"
    assert project_init(str(main_repo), name="rw-leak-guard", stack="python")["ok"] is True

    _git_run(main_repo, "worktree", "add", "-b", "feat/wt-rw-fail", str(wt), "HEAD")
    opened_conns: list[sqlite3.Connection] = []
    try:
        assert ProjectDbCoreAdapter.is_sql_export_deferred(wt) is True
        orig_open_rw = core_adapter._open_initialized_rw

        def _spy_open_rw(path: Path) -> sqlite3.Connection:
            conn = orig_open_rw(path)
            opened_conns.append(conn)
            return conn

        def _fail_mark(_path: Path) -> None:
            raise PermissionError("disk denied")

        monkeypatch.setattr(core_adapter, "_open_initialized_rw", _spy_open_rw)
        monkeypatch.setattr(core_adapter, "mark_deferred_sql_pending", _fail_mark)

        with pytest.raises(PermissionError, match="disk denied"):
            ProjectDbCoreAdapter.connect_rw(wt)

        assert len(opened_conns) == 1
        with pytest.raises(sqlite3.ProgrammingError):
            opened_conns[0].execute("SELECT 1")
    finally:
        for conn in opened_conns:
            conn.close()
        shutil.rmtree(wt, ignore_errors=True)


def test_sql_is_newer_rereads_db_mtime_on_concurrent_wal_truncate_to_zero(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Truncamento concorrente de -wal para 0 bytes por checkpoint re-lê db_path.stat() e evita falso positivo."""
    assert isolated_plugin_data.is_dir()
    agents_dir = tmp_path / "ws_wal_truncate" / ".agents"
    agents_dir.mkdir(parents=True)
    db_path, sql_path, wal_path = agents_dir / "project.db", agents_dir / "project.sql", agents_dir / "project.db-wal"
    now = time.time()
    db_path.write_bytes(b"sqlite-db"); sql_path.write_text("-- sql\n", encoding="utf-8"); wal_path.write_bytes(b"")
    os.utime(db_path, (now - 100.0, now - 100.0)); os.utime(sql_path, (now + 10.0, now + 10.0)); os.utime(wal_path, (now + 30.0, now + 30.0))

    orig_stat, db_stat_calls, wal_stat_calls = Path.stat, 0, 0
    def _racing_stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        nonlocal db_stat_calls, wal_stat_calls
        if self == wal_path:
            wal_stat_calls += 1
            os.utime(db_path, (now + 30.0, now + 30.0))
        elif self == db_path:
            db_stat_calls += 1
        return orig_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", _racing_stat)
    assert _sql_is_newer(db_path, sql_path) is False
    assert (wal_stat_calls, db_stat_calls) == (1, 2)
    monkeypatch.undo()
    os.utime(db_path, (now - 100.0, now - 100.0)); wal_path.write_bytes(b"x"); os.utime(wal_path, (now + 30.0, now + 30.0))
    assert _sql_is_newer(db_path, sql_path) is False


def test_clear_deferred_retries_transient_permission_error_and_raises_after_exhaustion(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """clear_deferred_sql_pending faz retry em PermissionError transitório e propaga após _REPLACE_ATTEMPTS."""
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_clear_retry"
    ws.mkdir()
    assert project_init(str(ws), name="clear-retry", stack="python")["ok"] is True
    db_path, sql_path = ProjectDbCoreAdapter.project_db_path(ws), ProjectDbCoreAdapter.project_sql_path(ws)
    marker, orig_unlink = repair_adapter._deferred_marker_path(db_path), Path.unlink

    # Caso 1: falha nas 2 primeiras tentativas, sucede na 3ª e invalida cache de sincronização
    repair_adapter.mark_deferred_sql_pending(db_path)
    repair_adapter._SYNC_CHECK_CACHE.clear()
    assert is_db_divergent_from_sql(db_path, sql_path, PROJECT_DB_USER_VERSION) is False
    assert len(repair_adapter._SYNC_CHECK_CACHE) == 1
    attempts, sleeps = 0, []
    monkeypatch.setattr(repair_adapter.time, "sleep", lambda sec: sleeps.append(sec))

    def _make_unlink(fail_limit: int, msg: str):
        def _fake_unlink(self: Path, missing_ok: bool = False) -> None:
            nonlocal attempts
            if self == marker:
                attempts += 1
                if attempts <= fail_limit:
                    raise PermissionError(msg)
            orig_unlink(self, missing_ok=missing_ok)
        return _fake_unlink

    monkeypatch.setattr(Path, "unlink", _make_unlink(2, "transient lock"))
    repair_adapter.clear_deferred_sql_pending(db_path)
    assert attempts == 3 and sleeps == [repair_adapter._REPLACE_BACKOFF_SEC] * 2
    assert not marker.exists() and repair_adapter.has_deferred_sql_pending(db_path) is False
    assert repair_adapter._SYNC_CHECK_CACHE == {}

    # Caso 2: falha em todas as _REPLACE_ATTEMPTS tentativas -> propaga PermissionError
    monkeypatch.undo()
    repair_adapter.mark_deferred_sql_pending(db_path)
    attempts, sleeps = 0, []
    monkeypatch.setattr(repair_adapter.time, "sleep", lambda sec: sleeps.append(sec))
    monkeypatch.setattr(Path, "unlink", _make_unlink(repair_adapter._REPLACE_ATTEMPTS + 1, "persistent lock"))
    with pytest.raises(PermissionError, match="persistent lock"):
        repair_adapter.clear_deferred_sql_pending(db_path)
    assert attempts == repair_adapter._REPLACE_ATTEMPTS
    assert sleeps == [repair_adapter._REPLACE_BACKOFF_SEC] * (repair_adapter._REPLACE_ATTEMPTS - 1)
    assert marker.is_file()


def test_export_deterministic_sql_deferred_serializes_mark_under_project_store_lock(
    fast_git_repo: Path, tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """export_deterministic_sql em worktree secundário executa mark_deferred_sql_pending dentro de _project_store_lock."""
    assert isolated_plugin_data.is_dir()
    main_repo, wt = fast_git_repo, tmp_path / "wt_export_lock"
    assert project_init(str(main_repo), name="export-lock", stack="python")["ok"] is True
    db_path, sql_path = ProjectDbCoreAdapter.project_db_path(main_repo), ProjectDbCoreAdapter.project_sql_path(main_repo)

    _git_run(main_repo, "worktree", "add", "-b", "feat/wt-export-lock", str(wt), "HEAD")
    try:
        assert ProjectDbCoreAdapter.is_sql_export_deferred(wt) is True
        orig_lock, orig_mark = core_adapter._project_store_lock, core_adapter.mark_deferred_sql_pending
        lock_active, locked_dirs, mark_states = False, [], []

        @contextmanager
        def _spy_lock(store_dir: Path) -> Iterator[None]:
            nonlocal lock_active
            locked_dirs.append(store_dir)
            with orig_lock(store_dir):
                lock_active = True
                try: yield
                finally: lock_active = False

        def _spy_mark(path: Path) -> None:
            mark_states.append((path, lock_active))
            orig_mark(path)

        monkeypatch.setattr(core_adapter, "_project_store_lock", _spy_lock)
        monkeypatch.setattr(core_adapter, "mark_deferred_sql_pending", _spy_mark)
        assert ProjectDbCoreAdapter.export_deterministic_sql(wt) == sql_path
        assert locked_dirs == [sql_path.parent] and mark_states == [(db_path, True)]
        assert lock_active is False and repair_adapter.has_deferred_sql_pending(db_path) is True
    finally:
        shutil.rmtree(wt, ignore_errors=True)

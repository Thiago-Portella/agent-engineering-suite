# Role: adapter
"""Testes E2E e regressões Rodada 2 (Spec 0016): auto-reparo automático, WAL, lock, Stop Gate e async_wait."""

from __future__ import annotations

import io, json, os, shutil, sqlite3, threading, time
from contextlib import closing
from pathlib import Path

import pytest

from suite.adapters.plugin_data_paths import project_db_backups_dir, updater_log_path
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, _rebuild_db_unlocked
from suite.adapters.project_schema_repair_adapter import (
    compute_sql_sha256, ensure_schema_synced_with_repair, read_applied_sql_sha256, workspace_state_key,
)
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers import hook_dispatcher
from suite.policies.hook_response_policy import extract_injected_messages
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.project_db_service import project_init, project_sync_modules, project_upsert_spec
from test_spec0016_resilience_and_stop_calibration import _seed_dual_spec_workspace, _seed_legacy_obsolete_db


def _newest_backup(db_path: Path) -> Path:
    key = workspace_state_key(db_path)
    backups = sorted(project_db_backups_dir().glob(f"{key}_*.db"), key=lambda p: (p.stat().st_mtime_ns, p.name))
    assert backups, f"Esperado backup em {project_db_backups_dir()} para chave {key}"
    return backups[-1]


def _edit_and_verify_single_file(ws: Path, conv: str, fpath: Path, body: str) -> dict:
    ws_l, vstore = [str(ws)], VerificationStoreAdapter()
    dispatch_hook_event("session-start", {"conversationId": conv, "workspacePaths": ws_l, "lastUserInput": f"Edit {conv}"})
    updated = body + "\n"
    pre = dispatch_hook_event("pre-tool", {"conversationId": conv, "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(fpath), "Content": updated, "Overwrite": True}}})
    assert pre["decision"] == "allow", pre
    fpath.write_text(updated, encoding="utf-8")
    _, digest = vstore.compute_candidate_entries_and_digest([str(fpath)])
    vstore.mark_tree_verified(conv, "pytest", digest)
    return dispatch_hook_event("stop", {"conversationId": conv, "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})


def test_c1_auto_repair_triggers_automatically_via_ensure_db_and_connect_rw(tmp_path: Path, isolated_plugin_data: Path) -> None:
    ws = tmp_path / "ws_auto_c1"
    ws.mkdir()
    assert project_init(str(ws), name="auto-c1", stack="python", verify_cmd="pytest")["ok"] is True
    project_upsert_spec(str(ws), spec_id="0016-auto", title="Auto", domain_scope="repair", status="active")
    db_path, sql_path = ProjectDbCoreAdapter.project_db_path(ws), ProjectDbCoreAdapter.project_sql_path(ws)

    # Caso 1: user_version obsoleto com mtime mais novo dispara auto-reparo automático via ensure_db(ws)
    _seed_legacy_obsolete_db(db_path, sql_path)
    assert ProjectDbCoreAdapter.ensure_db(ws) == db_path
    with closing(sqlite3.connect(str(db_path))) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 13
        assert conn.execute("SELECT id FROM specs WHERE id = '0016-auto'").fetchone() is not None
        assert [str(r[0]) for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
    assert _newest_backup(db_path).parent.parent == isolated_plugin_data

    # Caso 2: mudança de SHA-256 em project.sql com mtime <= project.db dispara auto-reparo via connect_rw(ws)
    marker_sql = "INSERT INTO project_meta (key, value, updated_at) VALUES ('sha_drift_marker', 'repaired', '2026-01-01T00:00:00Z');\nCOMMIT;\n"
    sql_path.write_text(sql_path.read_text(encoding="utf-8").replace("COMMIT;\n", marker_sql), encoding="utf-8")
    newer = max(sql_path.stat().st_mtime, time.time()) + 60.0
    os.utime(db_path, (newer, newer))
    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        row = conn.execute("SELECT value FROM project_meta WHERE key = 'sha_drift_marker'").fetchone()
        assert row is not None and row["value"] == "repaired"
        assert [str(r[0]) for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
    assert read_applied_sql_sha256(db_path) == compute_sql_sha256(sql_path)


def test_c1_wal_snapshot_backup_preserves_uncheckpointed_rows_and_corrupt_fallback(tmp_path: Path, isolated_plugin_data: Path) -> None:
    ws_src, ws_wal = tmp_path / "ws_wal_src", tmp_path / "ws_wal_target"
    ws_src.mkdir()
    assert project_init(str(ws_src), name="wal-proj", stack="python", verify_cmd="pytest")["ok"] is True
    src_db, src_sql = ProjectDbCoreAdapter.project_db_path(ws_src), ProjectDbCoreAdapter.project_sql_path(ws_src)
    with closing(sqlite3.connect(str(src_db))) as holder:
        holder.execute("BEGIN DEFERRED;"); holder.execute("SELECT COUNT(*) FROM specs;").fetchone()
        with closing(sqlite3.connect(str(src_db))) as writer:
            writer.execute("PRAGMA journal_mode = WAL;"); writer.execute("PRAGMA wal_autocheckpoint = 0;")
            writer.execute("INSERT INTO knowledge_notes (id, kind, priority, topic, body, updated_at) VALUES ('wal-only-note', 'pitfall', 'high', 'wal', 'Registro vivo no WAL', '2026-01-01T00:00:00Z');")
            writer.execute("PRAGMA user_version = 1;"); writer.commit()
        assert Path(f"{src_db}-wal").is_file() and Path(f"{src_db}-wal").stat().st_size > 0
        (ws_wal / ".agents").mkdir(parents=True)
        for fname in ("project.db", "project.db-wal", "project.db-shm", "project.sql"):
            if (cand := ws_src / ".agents" / fname).is_file(): shutil.copy2(cand, ws_wal / ".agents" / fname)

    wal_db = ProjectDbCoreAdapter.project_db_path(ws_wal)
    assert Path(f"{wal_db}-wal").stat().st_size > 0
    ProjectDbCoreAdapter.ensure_db(ws_wal)
    bkp_wal = _newest_backup(wal_db)
    assert bkp_wal.parent.parent == isolated_plugin_data
    with closing(sqlite3.connect(str(bkp_wal))) as bconn:
        row = bconn.execute("SELECT body FROM knowledge_notes WHERE id = 'wal-only-note'").fetchone()
        assert row is not None and row[0] == "Registro vivo no WAL"
        assert bconn.execute("PRAGMA integrity_check;").fetchall() == [("ok",)]

    corrupt_bytes = b"CORRUPT-SQLITE-HEADER-BYTES-0016"
    for suffix in ("-wal", "-shm"): Path(f"{src_db}{suffix}").unlink(missing_ok=True)
    src_db.write_bytes(corrupt_bytes)
    newer = max(src_sql.stat().st_mtime, time.time()) + 60.0
    os.utime(src_db, (newer, newer))
    ProjectDbCoreAdapter.ensure_db(ws_src)
    assert _newest_backup(src_db).read_bytes() == corrupt_bytes
    with closing(sqlite3.connect(str(src_db))) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 13
        assert [str(r[0]) for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]


def test_c1_concurrent_repair_double_checked_locking_single_rebuild(tmp_path: Path, isolated_plugin_data: Path) -> None:
    ws = tmp_path / "ws_conc"
    ws.mkdir()
    assert project_init(str(ws), name="conc", stack="python", verify_cmd="pytest")["ok"] is True
    db_path, sql_path = ProjectDbCoreAdapter.project_db_path(ws), ProjectDbCoreAdapter.project_sql_path(ws)
    _seed_legacy_obsolete_db(db_path, sql_path)
    barrier, calls, results, errors = threading.Barrier(2), [], [], []

    def _tracked_rebuild(d: Path, s: Path) -> None:
        calls.append(1); time.sleep(0.03); _rebuild_db_unlocked(d, s)

    def _worker() -> None:
        try:
            barrier.wait(timeout=3.0)
            results.append(ensure_schema_synced_with_repair(db_path, sql_path, 13, rebuild_fn=_tracked_rebuild))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=5.0)
    assert all(not t.is_alive() for t in threads) and errors == []
    assert len(calls) == 1 and sorted(results) == [False, True]
    with closing(sqlite3.connect(str(db_path))) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 13
        assert [str(r[0]) for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]


@pytest.mark.parametrize(
    ("event_name", "raw_stdin", "expect_warning"),
    [("pre-tool", "{broken", True), ("stop", "{broken", True), ("pre-tool", "[1,2,3]", True),
     ("session-start", "[1,2,3]", True), ("pre-invocation", "{broken", True), ("post-tool", "{broken", True),
     ("pre-tool", "", False), ("stop", "", False)],
)
def test_c2_stdin_malformed_non_dict_and_empty_fail_open(
    event_name: str, raw_stdin: str, expect_warning: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(hook_dispatcher, "try_remote_hook_dispatch", lambda _e, _p: None)
    monkeypatch.setattr(hook_dispatcher, "dispatch_hook_event", lambda ev, _pl: {} if ev in {"session-start", "pre-invocation", "post-tool"} else {"decision": "allow"})
    monkeypatch.setattr(hook_dispatcher.sys, "stdin", io.StringIO(raw_stdin))
    rc = hook_dispatcher.main([event_name])
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert rc == 0
    assert "systemMessage" not in out
    if event_name in {"pre-tool", "stop"}:
        assert out == {"decision": "allow"}
    elif event_name == "post-tool":
        assert out == {}
    if expect_warning:
        assert "[hook_dispatcher]" in captured.err
        assert "[SUITE-HOOK-WARNING]" in updater_log_path().read_text(encoding="utf-8")
        if event_name in {"session-start", "pre-invocation"}:
            assert set(out.keys()) == {"injectSteps"}
            assert "[SUITE-HOOK-WARNING]" in "\n".join(extract_injected_messages(out))
    else:
        assert captured.err == ""
        assert "injectSteps" not in out


def test_c3_e2e_stop_gate_binding_failsafe_draft_ignore_and_modules_sync(tmp_path: Path) -> None:
    ws = tmp_path / "ws_e2e_c3"
    mod = _seed_dual_spec_workspace(ws)
    project_upsert_spec(str(ws), spec_id="spec-draft", title="Draft", domain_scope="draft-s", status="draft")
    ws_l, conv, vstore = [str(ws)], "e2e-c3", VerificationStoreAdapter()
    stop_payload = {"conversationId": conv, "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
    assert _edit_and_verify_single_file(ws, conv, mod, "# Role: policy\ndef calc(x: int) -> int:\n    return x + 5\n")["decision"] == "allow"

    def _upsert_spec_pre(spec_id: str, status: str) -> dict:
        return dispatch_hook_event("pre-tool", {"conversationId": conv, "workspacePaths": ws_l, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": "project_upsert_spec", "Arguments": {"spec_id": spec_id, "status": status}}}})

    assert _upsert_spec_pre("spec-draft", "draft")["decision"] == "allow"
    assert vstore.get_tree_state(conv)["active_spec_id"] == ""
    assert _upsert_spec_pre("spec-old", "active")["decision"] == "allow"
    res_old = dispatch_hook_event("stop", stop_payload)
    assert res_old["decision"] == "continue" and ("spec-old" in res_old["reason"] or "old-c1" in res_old["reason"])
    assert _upsert_spec_pre("spec-cur", "active")["decision"] == "allow"
    assert dispatch_hook_event("stop", stop_payload)["decision"] == "allow"

    for invalid_sid in ("spec-inexistente", "spec-draft"):
        vstore.set_active_spec(conv, invalid_sid)
        res_fb = dispatch_hook_event("stop", stop_payload)
        assert res_fb["decision"] == "continue" and ("spec-old" in res_fb["reason"] or "old-c1" in res_fb["reason"])

    vstore.set_active_spec(conv, "")
    assert dispatch_hook_event("stop", stop_payload)["decision"] == "allow"
    (ws / "src" / "untracked_policy.py").write_text("# Role: policy\ndef f() -> int:\n    return 0\n", encoding="utf-8")
    res_mod = dispatch_hook_event("stop", stop_payload)
    assert res_mod["decision"] == "continue" and "untracked_policy.py" in res_mod["reason"]


def test_c4_e2e_stop_gate_sensitive_and_non_sensitive_single_file_edits(tmp_path: Path) -> None:
    cases = [
        ("src/migrations/0001_init.py", "# Role: policy\ndef up() -> int:\n    return 1\n", True),
        ("src/auth/__init__.py", "# Role: policy\nVAL = 1\n", True),
        ("src/auth.service.ts", "// Role: service\nexport const ok = 1;\n", True),
        ("src/services/AuthService.ts", "// Role: service\nexport const ok = 1;\n", True),
        ("src/auth_service/login.py", "# Role: service\ndef login() -> bool:\n    return True\n", True),
        ("src/dashboard/view.py", "# Role: controller\ndef render() -> str:\n    return 'ok'\n", False),
        ("src/author/bio.py", "# Role: entity\ndef bio() -> str:\n    return 'ok'\n", False),
        ("tests/test_auth.py", "# Role: adapter\ndef test_a() -> None:\n    token = 'ok'\n    assert token == 'ok'\n", False),
    ]
    for idx, (rel, body, expect_review) in enumerate(cases):
        ws = tmp_path / f"ws_c4_{idx}"
        fpath = ws / rel; fpath.parent.mkdir(parents=True, exist_ok=True); fpath.write_text(body, encoding="utf-8")
        res = _edit_and_verify_single_file(ws, f"c4-e2e-{idx}", fpath, body)
        if expect_review:
            assert res["decision"] == "continue", rel
            assert "security-reviewer" in res["reason"] and "spec-reviewer" in res["reason"], rel
        else:
            assert res["decision"] == "allow", rel

    ws_c, ws_c2, body = tmp_path / "ws_e2e_c4_custom", tmp_path / "ws_e2e_c4_custom_ok", "# Role: policy\ndef post() -> int:\n    return 1\n"
    ledger = ws_c / "src" / "custom_ledger" / "entry.py"
    ledger.parent.mkdir(parents=True); ledger.write_text(body, encoding="utf-8")
    assert project_init(str(ws_c), name="custom-sens", stack="python", sensitive_paths=["custom_ledger"])["ok"] is True
    project_sync_modules(str(ws_c))
    res_c = _edit_and_verify_single_file(ws_c, "c4-cust", ledger, body)
    assert res_c["decision"] == "continue" and "security-reviewer" in res_c["reason"] and "spec-reviewer" in res_c["reason"]

    auth_other = ws_c2 / "src" / "auth" / "login.py"
    auth_other.parent.mkdir(parents=True); auth_other.write_text(body, encoding="utf-8")
    assert project_init(str(ws_c2), name="custom-ok", stack="python", sensitive_paths=["custom_ledger"])["ok"] is True
    project_sync_modules(str(ws_c2))
    assert _edit_and_verify_single_file(ws_c2, "c4-cust-ok", auth_other, body)["decision"] == "allow"


def test_c5_multi_child_pending_spawn_keeps_async_wait_and_noop_fast_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws_c5_multi"
    (ws / "src").mkdir(parents=True)
    mod, ws_l, vstore = ws / "src" / "step_policy.py", [str(ws)], VerificationStoreAdapter()
    code = "# Role: policy\ndef step(v: int) -> int:\n    return v + 1\n"
    dispatch_hook_event("session-start", {"conversationId": "orch-multi", "workspacePaths": ws_l, "lastUserInput": "Wave"})
    assert dispatch_hook_event("pre-tool", {"conversationId": "orch-multi", "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(mod), "Content": code}}})["decision"] == "allow"
    mod.write_text(code, encoding="utf-8")
    dispatch_hook_event("pre-tool", {"conversationId": "orch-multi", "workspacePaths": ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder", "n": 2}}})

    dispatch_hook_event("session-start", {"conversationId": "child-m1", "workspacePaths": ws_l, "lastUserInput": ""})
    assert dispatch_hook_event("stop", {"conversationId": "child-m1", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})["decision"] == "allow"
    assert vstore.get_tree_state("orch-multi")["async_wait_ts"] > 0.0
    assert dispatch_hook_event("stop", {"conversationId": "orch-multi", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})["decision"] == "allow"

    vstore.set_async_wait("absent-conv-c5", armed=False)
    with closing(vstore.store.connect()) as conn:
        assert conn.execute("SELECT 1 FROM verification_trees WHERE root_session_id = ?", ("absent-conv-c5",)).fetchone() is None
    vstore.set_active_spec("zero-wait-c5", "spec-z")
    monkeypatch.setattr(vstore, "_immediate_tx", lambda: (_ for _ in ()).throw(AssertionError("write tx indevida")))
    vstore.set_async_wait("zero-wait-c5", armed=False)
    vstore.set_async_wait("absent-conv-c5", armed=False)

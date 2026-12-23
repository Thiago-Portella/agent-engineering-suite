# Role: adapter
"""Regressões R3 da Spec 0023: git diff/ls-files real, downgrade fail-closed no Stop/CLI, WAL, BOM, Unicode e IPC."""

from __future__ import annotations

import io, json, sqlite3, subprocess, sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import git_diff_stats_adapter, hook_ipc_adapter, project_db_core_adapter as pdca
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, SchemaDowngradeError
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers import hook_dispatcher, suite_cli
from suite.policies.agent_gate_policy import requires_independent_reviews
from suite.policies.change_impact_policy import (
    is_critical_runtime_config,
    parse_project_sql_versions,
    relativize_to_workspace,
)
from suite.policies.project_schema_ddl import PROJECT_DB_USER_VERSION, PROJECT_SCHEMA_SQL
from suite.services.verification_service import evaluate_stop_gate

_FUTURE_DB_USER_VERSION = PROJECT_DB_USER_VERSION + 1


def _seed_future_workspace(ws: Path) -> tuple[Path, Path, bytes]:
    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("PRAGMA synchronous = OFF;")
        conn.executescript(PROJECT_SCHEMA_SQL)
        conn.execute(f"PRAGMA user_version = {_FUTURE_DB_USER_VERSION};")
        conn.commit()
    hdr = f"-- agent-engineering-suite project store (schema_version=1, user_version={_FUTURE_DB_USER_VERSION})"
    sql_path.write_text(f"{hdr}\nBEGIN TRANSACTION;\n-- SENTINEL_R3_FUTURE\nCOMMIT;\n", encoding="utf-8", newline="\n")
    return db_path, sql_path, sql_path.read_bytes()


def test_r3_git_diff_stats_real_repo_tracked_zero_diff_binary_and_untracked(fast_git_repo: Path) -> None:
    # Arrange: arquivo rastreado (50L, 0 diff) + binário rastreado modificado + arquivo ignorado
    repo = fast_git_repo
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "assets").mkdir(parents=True, exist_ok=True)
    app_py = repo / "src" / "app.py"
    app_py.write_text("# Role: policy\n" + "\n".join(f"x_{i} = {i}" for i in range(49)) + "\n", encoding="utf-8")
    bin_file = repo / "assets" / "blob.bin"
    bin_file.write_bytes(b"\x00\xff\x01\xfe\n" * 40)
    (repo / ".gitignore").write_text("ignored.sh\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/app.py", "assets/blob.bin", ".gitignore"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=str(repo), check=True, capture_output=True)
    assert len(app_py.read_text(encoding="utf-8").splitlines()) == 50

    # Modifica apenas o binário (emite "-\t-\tassets/blob.bin" no --numstat) e cria arquivo ignorado
    bin_file.write_bytes(b"\x00\xfe\xff\x02\n" * 45)
    ignored_sh = repo / "ignored.sh"
    ignored_sh.write_text("\n".join(f"echo {i}" for i in range(40)) + "\n", encoding="utf-8")

    # Act & Assert (negativo/fronteira): rastreado com 0 diff, binário e ignorado não são contados
    stats_clean = git_diff_stats_adapter.measure_changed_lines_by_file(
        repo, candidate_files=[str(app_py), str(bin_file), str(ignored_sh)]
    )
    assert stats_clean == {}
    assert "src/app.py" not in stats_clean
    assert "assets/blob.bin" not in stats_clean
    assert "ignored.sh" not in stats_clean
    assert requires_independent_reviews(["src/app.py"], [], changed_lines_by_file=stats_clean) is False
    assert requires_independent_reviews(["assets/blob.bin"], [], changed_lines_by_file=stats_clean) is False

    # Act & Assert (positivo): arquivo novo genuinamente untracked (35L) é encontrado via ls-files e exige revisão
    deploy_sh = repo / "deploy.sh"
    deploy_sh.write_text("\n".join(f"echo {i}" for i in range(35)) + "\n", encoding="utf-8")
    stats_untracked = git_diff_stats_adapter.measure_changed_lines_by_file(
        repo, candidate_files=[str(app_py), str(bin_file), str(ignored_sh), str(deploy_sh)]
    )
    assert stats_untracked == {"deploy.sh": 35}
    assert "src/app.py" not in stats_untracked and "assets/blob.bin" not in stats_untracked
    assert requires_independent_reviews(["deploy.sh"], [], changed_lines_by_file=stats_untracked) is True


def test_r3_schema_downgrade_fail_closed_in_stop_gate_hook_dispatcher_and_cli_verify(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert isolated_plugin_data.is_dir()
    ws_future = tmp_path / "ws_r3_future"
    (ws_future / "src").mkdir(parents=True)
    _, sql_future, orig_sql = _seed_future_workspace(ws_future)
    tiny_py = ws_future / "src" / "tiny.py"
    tiny_py.write_text("# Role: policy\ndef calc() -> int:\n    return 1\n# l4\n# l5\n", encoding="utf-8")

    # Arrange: 1 arquivo pequeno (5L, is_new_file=False) já verificado -> need_reviews=False -> alcança linha 242
    store = PresenceStoreAdapter()
    vstore = VerificationStoreAdapter(store)
    vstore.mark_tree_dirty("r3-stop-future", str(tiny_py), is_new_file=False, repo_root=str(ws_future))
    _, dig = vstore.compute_candidate_entries_and_digest([str(tiny_py)], workspace=ws_future)
    vstore.mark_tree_verified("r3-stop-future", "pytest", dig, mutants_survived=0)
    stop_payload = {"terminationReason": "NO_TOOL_CALL", "conversationId": "r3-stop-future", "workspacePaths": [str(ws_future)]}

    # Act & Assert: evaluate_stop_gate e hook_dispatcher.main(["stop"]) falham fechado (nunca allow)
    stop_res = evaluate_stop_gate(stop_payload, store=store)
    assert stop_res["decision"] == "continue"
    assert "downgrade" in stop_res["reason"].lower()

    with monkeypatch.context() as mp:
        mp.setattr(sys, "stdin", io.StringIO(json.dumps(stop_payload)))
        rc_hook = hook_dispatcher.main(["stop"])
    hook_cap = capsys.readouterr()
    hook_out = json.loads(hook_cap.out)
    assert rc_hook == 0
    assert hook_out["decision"] == "continue"
    assert "downgrade" in hook_out.get("reason", "").lower()
    assert "Traceback" not in hook_cap.err

    # Act & Assert: suite-cli verify retorna exit 1, JSON válido {"ok": false, "error": ...} e zero Traceback
    rc_verify = suite_cli.main(["verify", "--workspace", str(ws_future), "--conv-id", "r3-future"])
    ver_cap = capsys.readouterr()
    ver_out = json.loads(ver_cap.out)
    assert rc_verify == 1
    assert ver_out["ok"] is False
    assert "downgrade" in ver_out["error"].lower()
    assert "Traceback" not in ver_cap.err
    assert sql_future.read_bytes() == orig_sql


def test_r3_wal_uncheckpointed_invalidation_bom_unicode_and_ipc_server_close(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isolated_plugin_data.is_dir()

    # 1. WAL sem checkpoint: aquece _db_stat_key na versão atual, altera user_version futuro só no -wal e valida SchemaDowngradeError
    ws_wal = tmp_path / "ws_r3_wal"
    db_wal = ProjectDbCoreAdapter.project_db_path(ws_wal)
    wal_sidecar = Path(f"{db_wal}-wal")
    with closing(pdca._open_initialized_rw(db_wal)) as conn_cur:
        assert str(conn_cur.execute("PRAGMA journal_mode;").fetchone()[0]).lower() == "wal"
        assert pdca._is_db_initialized(db_wal) is True
        db_stat_before = (db_wal.stat().st_size, db_wal.stat().st_mtime_ns)
        with closing(sqlite3.connect(str(db_wal))) as conn_future:
            conn_future.execute("PRAGMA wal_autocheckpoint = 0;")
            conn_future.execute(f"PRAGMA user_version = {_FUTURE_DB_USER_VERSION};")
            conn_future.commit()
        assert wal_sidecar.is_file() and wal_sidecar.stat().st_size > 0
        assert (db_wal.stat().st_size, db_wal.stat().st_mtime_ns) == db_stat_before
        assert pdca._is_db_initialized(db_wal) is False
        with pytest.raises(SchemaDowngradeError):
            pdca._open_initialized_rw(db_wal)

    # 2. BOM UTF-8, Unicode ß (casefold) e exclusão de build/hooks.json
    assert parse_project_sql_versions("\ufeff-- agent-engineering-suite project store (schema_version=1, user_version=14)\n") == (1, 14)
    assert parse_project_sql_versions("\ufeff-- agent-engineering-suite project store (schema_version=1)\n") == (1, None)
    assert relativize_to_workspace("C:/Straße/repo/src/app.py", "C:/straße/repo") == "src/app.py"
    assert relativize_to_workspace("C:/STRASSE/repo/src/app.py", "C:/straße/repo") == "src/app.py"
    assert is_critical_runtime_config("build/hooks.json") is False
    assert is_critical_runtime_config("hooks.json") is True

    # 3. start_hook_ipc_server chama server_close() se _write_private_descriptor_atomic falhar com OSError
    close_calls: list[Any] = []
    orig_close = hook_ipc_adapter._HookIpcTcpServer.server_close

    def _spy_close(self: Any) -> None:
        close_calls.append(self)
        orig_close(self)

    def _fail_write(_path: Path, _text: str) -> None:
        raise OSError("simulated descriptor write failure")

    monkeypatch.setattr(hook_ipc_adapter._HookIpcTcpServer, "server_close", _spy_close)
    monkeypatch.setattr(hook_ipc_adapter, "_write_private_descriptor_atomic", _fail_write)
    with pytest.raises(OSError, match="simulated descriptor write failure"):
        hook_ipc_adapter.start_hook_ipc_server(lambda _ev, _pl: {"decision": "allow"})
    assert len(close_calls) == 1
    assert not hook_ipc_adapter.hook_ipc_descriptor_path().exists()

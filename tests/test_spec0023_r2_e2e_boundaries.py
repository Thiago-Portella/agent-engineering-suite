# Role: adapter
"""Testes E2E da Rodada 2 da Spec 0023: anti-downgrade, IPC, build/, numstat, modo leve e mutação."""

from __future__ import annotations

import io, json, os, shutil, socket, sqlite3, subprocess, sys, threading
from contextlib import closing
from pathlib import Path
from typing import Any
import pytest

from suite.adapters import git_diff_stats_adapter, hook_ipc_adapter, hook_ipc_fingerprint_adapter, verification_state_adapter
from suite.adapters.plugin_data_paths import updater_log_path
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, SchemaDowngradeError, _open_initialized_rw
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers import hook_dispatcher, suite_cli
from suite.policies.change_impact_policy import (
    exceeds_substantial_change_threshold, is_dirty_tracked_file, is_reviewable_entrypoint_or_tool,
    is_schema_downgrade_risk, parse_git_numstat_changed_lines, relativize_to_workspace,
)
from suite.policies.project_schema_ddl import PROJECT_DB_USER_VERSION, PROJECT_SCHEMA_SQL
from suite.services.project_db_service import project_init, project_sync_modules, project_upsert_spec
from suite.services.project_gate_service import read_project_sensitive_paths, validate_and_record_project_review
from suite.services.review_certification_service import get_tree_gate_status
from suite.services.verification_service import evaluate_stop_gate, process_post_tool_gate, process_pre_tool_gate


def _seed_vstore(ws: Path, tpl_db: Path, *, db_ver: int | None, sql_ver: int | None, sql_newer: bool = False) -> tuple[Path, Path, bytes]:
    db_path, sql_path = ProjectDbCoreAdapter.project_db_path(ws), ProjectDbCoreAdapter.project_sql_path(ws)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_ver is not None:
        if not tpl_db.is_file():
            with closing(sqlite3.connect(str(tpl_db))) as conn:
                conn.execute("PRAGMA synchronous = OFF;"); conn.executescript(PROJECT_SCHEMA_SQL); conn.commit()
        shutil.copyfile(tpl_db, db_path)
        with closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute("PRAGMA synchronous = OFF;"); conn.execute(f"PRAGMA user_version = {int(db_ver)};"); conn.commit()
    if sql_ver is not None:
        hdr = f"-- agent-engineering-suite project store (schema_version=1, user_version={int(sql_ver)})"
        sql_path.write_text(f"{hdr}\nBEGIN TRANSACTION;\n-- SENTINEL_V{sql_ver}\nCOMMIT;\n", encoding="utf-8", newline="\n")
        if sql_newer and db_path.is_file():
            newer_ts = db_path.stat().st_mtime + 20.0
            os.utime(sql_path, (newer_ts, newer_ts))
    return db_path, sql_path, (sql_path.read_bytes() if sql_path.is_file() else b"")


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def test_r2_c1_connect_ro_rw_sensitive_paths_and_cli_downgrade_boundaries(
    tmp_path: Path, isolated_plugin_data: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_path, tpl_db = updater_log_path(isolated_plugin_data), tmp_path / "_tpl.db"
    cur_ver, future_ver = PROJECT_DB_USER_VERSION, PROJECT_DB_USER_VERSION + 1
    assert cur_ver == 14 and future_ver == 15
    for label, db_ver, sql_ver, sql_newer in (
        ("no_db_sql_future", None, future_ver, False),
        ("db_cur_sql_future_newer", cur_ver, future_ver, True),
        ("db_future_sql_cur_newer", future_ver, cur_ver, True),
    ):
        ws = tmp_path / f"ws_{label}"
        _, sql_path, orig_bytes = _seed_vstore(ws, tpl_db, db_ver=db_ver, sql_ver=sql_ver, sql_newer=sql_newer)
        before = _read_text(log_path)
        with pytest.raises(SchemaDowngradeError):
            ProjectDbCoreAdapter.connect_ro(ws)
        with pytest.raises(SchemaDowngradeError):
            ProjectDbCoreAdapter.execute_readonly_query(ws, "SELECT id FROM specs")
        assert sql_path.read_bytes() == orig_bytes
        delta = _read_text(log_path)[len(before) :].lower()
        assert "schema_anti_downgrade" in delta and "user_version" in delta

    ws_future = tmp_path / "ws_rw_future"
    db_future, sql_future, orig_future = _seed_vstore(ws_future, tpl_db, db_ver=future_ver, sql_ver=future_ver)
    with pytest.raises(SchemaDowngradeError):
        _open_initialized_rw(db_future)
    assert sql_future.read_bytes() == orig_future
    assert read_project_sensitive_paths(str(ws_future)) is None

    hooks_future = ws_future / "hooks.json"
    hooks_future.write_text('{"hooks": []}\n', encoding="utf-8")
    store = PresenceStoreAdapter()
    vstore = VerificationStoreAdapter(store)
    vstore.mark_tree_dirty("c1-stop", str(hooks_future), is_new_file=False, repo_root=str(ws_future))
    _, dig = vstore.compute_candidate_entries_and_digest([str(hooks_future)], workspace=ws_future)
    vstore.mark_tree_verified("c1-stop", "pytest", dig, mutants_survived=0)
    stop_res = evaluate_stop_gate({"terminationReason": "NO_TOOL_CALL", "conversationId": "c1-stop", "workspacePaths": [str(ws_future)]}, store=store)
    assert stop_res["decision"] == "continue" and "REVISÃO INDEPENDENTE OBRIGATÓRIA" in stop_res["reason"]

    rc = suite_cli.main(["project", "query", "--workspace", str(ws_future), "--sql", "SELECT id FROM specs"])
    captured = capsys.readouterr()
    assert rc == 1 and "Traceback" not in captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is False and "downgrade" in payload["error"].lower()


def test_r2_c2_hook_dispatcher_stale_fallback_and_ipc_server_stale_shutdown(
    isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fp = hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint()
    desc_path = hook_ipc_adapter.hook_ipc_descriptor_path()
    desc_path.write_text(json.dumps({**fp, "port": 54321, "token": "tok-old", "pid": 9999, "code_fingerprint": "0" * 64}), encoding="utf-8")

    connect_calls, local_calls, orig_local = [], [], hook_dispatcher.dispatch_hook_event
    with monkeypatch.context() as mp:
        mp.setattr(socket, "create_connection", lambda *a, **kw: connect_calls.append(a))
        mp.setattr(hook_dispatcher, "dispatch_hook_event", lambda ev, pl: (local_calls.append(ev), orig_local(ev, pl))[1])
        mp.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": "c2-fb", "toolCall": {"name": "read_file", "args": {}}})))
        rc = hook_dispatcher.main(["pre-tool"])
    assert rc == 0 and json.loads(capsys.readouterr().out).get("decision") == "allow"
    assert connect_calls == [] and local_calls == ["pre-tool"]

    handler_calls: list[str] = []
    srv = hook_ipc_adapter.start_hook_ipc_server(lambda ev, _pl: (handler_calls.append(ev), {"decision": "allow"})[1])
    stopped_ev, orig_stop, log_path = threading.Event(), hook_ipc_adapter.stop_hook_ipc_server, updater_log_path(isolated_plugin_data)
    before_log = _read_text(log_path)
    try:
        desc_live = json.loads(desc_path.read_text(encoding="utf-8"))
        with monkeypatch.context() as mp:
            mp.setattr(hook_ipc_adapter, "stop_hook_ipc_server", lambda s: (orig_stop(s), stopped_ev.set())[0])
            mp.setattr(hook_ipc_fingerprint_adapter, "compute_suite_code_fingerprint", lambda *_a, **_kw: {**fp, "code_fingerprint": "a" * 64})
            req = (json.dumps({"token": desc_live["token"], "event": "pre-tool", "payload": {}}) + "\n").encode("utf-8")
            with socket.create_connection(("127.0.0.1", int(desc_live["port"])), timeout=1.0) as sock:
                sock.settimeout(2.0); sock.sendall(req); resp_line = sock.makefile("rb").readline()
            assert json.loads(resp_line.decode("utf-8")) == {"ipc_ok": False, "error": "stale_server"}
            assert stopped_ev.wait(timeout=2.0) is True
        assert not desc_path.exists()
        assert handler_calls == []
        delta = _read_text(log_path)[len(before_log) :].lower()
        assert "hook_ipc_server" in delta and "defasado" in delta
    finally:
        orig_stop(srv)


def test_r2_c4_e2e_build_and_tests_ancestor_repo_dirty_post_tool_git_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "build" / "my-app"
    for sub in (".git", "src", "build", ".agents"):
        (ws / sub).mkdir(parents=True)
    hooks_path, app_path, out_json = ws / "hooks.json", ws / "src" / "app.py", ws / "build" / "out.json"
    readme_path, proj_sql = ws / "README.md", ws / ".agents" / "project.sql"
    for p, txt in ((hooks_path, '{"hooks": []}\n'), (out_json, '{"a": 1}\n'), (readme_path, "# Doc\n"), (proj_sql, "COMMIT;\n")):
        p.write_text(txt, encoding="utf-8")

    store = PresenceStoreAdapter()
    vstore = VerificationStoreAdapter(store)
    deny_app = process_pre_tool_gate({"conversationId": "c4-u7", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(app_path), "Content": "def f():\n    return 1\n"}}}, store=store)
    assert deny_app["decision"] == "deny" and "Role:" in deny_app["reason"]
    allow_app = process_pre_tool_gate({"conversationId": "c4-u7", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(app_path), "Content": "# Role: policy\ndef f() -> int:\n    return 1\n"}}}, store=store)
    assert allow_app["decision"] == "allow" and vstore.get_tree_state("c4-u7")["dirty_code"] is True
    allow_hooks = process_pre_tool_gate({"conversationId": "c4-hk", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(hooks_path), "Content": '{"hooks": ["PreToolUse"]}\n'}}}, store=store)
    assert allow_hooks["decision"] == "allow" and vstore.get_tree_state("c4-hk")["dirty_code"] is True
    ws_tests = tmp_path / "tests" / "my-app"
    (ws_tests / "src").mkdir(parents=True)
    assert process_pre_tool_gate({"conversationId": "c4-t", "workspacePaths": [str(ws_tests)], "toolCall": {"name": "write_file", "args": {"Path": str(ws_tests / "src" / "x.py"), "Content": "x = 1\n"}}}, store=store)["decision"] == "deny"

    monkeypatch.setattr(verification_state_adapter, "run_silent", lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout=" M hooks.json\n M README.md\n M .agents/project.sql\n?? build/out.json\n", stderr=""))
    git_found = verification_state_adapter.inspect_git_modified_code_files(ws)
    assert hooks_path.resolve() in git_found
    assert all(p.resolve() not in git_found for p in (readme_path, proj_sql, out_json))

    log_path = updater_log_path()
    log_before = _read_text(log_path)
    sh_pl = {"conversationId": "c4-sh", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "python touch_hooks.py"}}}
    assert process_pre_tool_gate(sh_pl, store=store)["decision"] == "allow"
    hooks_path.write_text('{"hooks": ["Stop"]}\n', encoding="utf-8")
    touched_sig: list[bool] = []
    process_post_tool_gate(sh_pl, store=store, touched_signal=touched_sig)
    assert touched_sig == [True] and vstore.get_tree_state("c4-sh")["dirty_code"] is True
    assert "post_tool_gate" not in _read_text(log_path)[len(log_before) :]

    entries, digest = vstore.compute_candidate_entries_and_digest([str(hooks_path), str(out_json)], workspace=ws)
    assert [e[0] for e in entries] == [str(hooks_path.resolve())] and len(digest) == 64
    assert is_dirty_tracked_file(relativize_to_workspace(str(out_json), str(ws))) is False
    stop_dirty = evaluate_stop_gate({"terminationReason": "NO_TOOL_CALL", "conversationId": "c4-sh", "workspacePaths": [str(ws)]}, store=store)
    assert stop_dirty["decision"] == "continue" and "VERIFICAÇÃO COMPLETA OBRIGATÓRIA" in stop_dirty["reason"]


def test_r2_c5_numstat_untracked_stop_gate_status_and_light_mode_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo_c5_e2e"
    (repo / ".git").mkdir(parents=True); (repo / "src").mkdir(parents=True)
    app_py = repo / "src" / "app.py"
    app_py.write_text("# Role: policy\ndef f() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "deploy.sh").write_text("\n".join(f"echo {i}" for i in range(35)) + "\n", encoding="utf-8")

    seen_cmds: list[list[str]] = []
    def _runner(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(argv))
        out = "deploy.sh\n" if "ls-files" in argv else "15\t15\tsrc/app.py\n5\t3\t.github/workflows/ci.yml\n40\t10\tsrc/other.py\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    stats = git_diff_stats_adapter.measure_changed_lines_by_file(
        repo, candidate_files=[str(repo / "SRC" / "APP.PY"), ".github/workflows/ci.yml", str(repo / "deploy.sh"), "../escape.sh"], runner=_runner
    )
    assert seen_cmds and "-c" in seen_cmds[0] and "core.quotePath=false" in seen_cmds[0] and "--no-renames" in seen_cmds[0]
    assert any("ls-files" in cmd and "--others" in cmd for cmd in seen_cmds)
    assert stats == {"src/app.py": 30, ".github/workflows/ci.yml": 8, "deploy.sh": 35}

    store = PresenceStoreAdapter()
    vstore = VerificationStoreAdapter(store)
    vstore.mark_tree_dirty("c5-lines", str(app_py), is_new_file=False, repo_root=str(repo))
    _, dig = vstore.compute_candidate_entries_and_digest([str(app_py)], workspace=repo)
    vstore.mark_tree_verified("c5-lines", "pytest", dig, mutants_survived=0)

    monkeypatch.setattr(git_diff_stats_adapter, "run_silent", lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout="20\t9\tsrc/app.py\n", stderr=""))
    assert get_tree_gate_status(str(repo), "c5-lines")["requires_reviews"] is False
    assert evaluate_stop_gate({"terminationReason": "NO_TOOL_CALL", "conversationId": "c5-lines", "workspacePaths": [str(repo)]}, store=store)["decision"] == "allow"

    monkeypatch.setattr(git_diff_stats_adapter, "run_silent", lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout="20\t10\tsrc/app.py\n", stderr=""))
    st30 = get_tree_gate_status(str(repo), "c5-lines")
    assert st30["requires_reviews"] is True and len(st30["pending_reviews"]) == 2
    stop30 = evaluate_stop_gate({"terminationReason": "NO_TOOL_CALL", "conversationId": "c5-lines", "workspacePaths": [str(repo)]}, store=store)
    assert stop30["decision"] == "continue" and "REVISÃO INDEPENDENTE OBRIGATÓRIA" in stop30["reason"]

    ws_light = tmp_path / "ws_light_rev"
    (ws_light / "src").mkdir(parents=True)
    (ws_light / "src" / "app.py").write_text("# Role: policy\ndef calc() -> int:\n    return 1\n", encoding="utf-8")
    assert project_init(str(ws_light), name="light", stack="python", verify_cmd="pytest")["ok"] is True
    project_sync_modules(str(ws_light))
    project_upsert_spec(str(ws_light), spec_id="0001-done", title="Done", status="completed")
    ev = {"reachability": ["src/app.py -> entrypoint CLI"], "orphans_checked": True, "vision_alignment": "no_vision_doc", "e2e_evidence": "pytest tests/test_app.py OK"}
    ok_l, msg_l, meta_l = validate_and_record_project_review(workspace=str(ws_light), spec_id=None, files_digest="a" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-light", verdict="APPROVED", evidence=ev, gaps=None, summary="light ok", verifications=None)
    assert ok_l is True and msg_l == "OK" and meta_l["project_store"] is True
    project_upsert_spec(str(ws_light), spec_id="0002-draft", title="Draft", status="draft")
    ok_d, msg_d, _ = validate_and_record_project_review(workspace=str(ws_light), spec_id=None, files_digest="a" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-draft", verdict="APPROVED", evidence=ev, gaps=None, summary="blocked", verifications=None)
    assert ok_d is False and "rascunho" in msg_d.lower()


def test_r2_mutant_killing_relativize_and_numstat_target_paths() -> None:
    assert relativize_to_workspace("./src\\app.py", None) == "src/app.py"
    assert relativize_to_workspace("C:\\Build\\My-App\\src\\app.py", "c:/build/my-app") == "src/app.py"
    assert relativize_to_workspace("/tmp/build/my-app/hooks.json", "/tmp/build/my-app/") == "hooks.json"
    assert relativize_to_workspace("/tmp/build/my-app-2/hooks.json", "/tmp/build/my-app") == "/tmp/build/my-app-2/hooks.json"
    numstat = "4\t2\tsrc/a.py\n3\t1\tsrc/a.py\n2\t5\t.github/workflows/ci.yml\n9\t9\tsrc/other.py\n-\t-\tbin.dat\n"
    assert parse_git_numstat_changed_lines(numstat) == {"src/a.py": 10, ".github/workflows/ci.yml": 7, "src/other.py": 18}
    assert parse_git_numstat_changed_lines(numstat, target_paths=["SRC/A.PY", "./.github/workflows/ci.yml", ""]) == {"src/a.py": 10, ".github/workflows/ci.yml": 7}
    assert parse_git_numstat_changed_lines(numstat, target_paths=[]) == {}
    assert exceeds_substantial_change_threshold({"conftest.py": 80}) is False
    assert is_reviewable_entrypoint_or_tool("tools/README.md") is False
    assert is_schema_downgrade_risk(db_user_version=None, sql_user_version=PROJECT_DB_USER_VERSION, expected_user_version=PROJECT_DB_USER_VERSION) is False
    assert is_schema_downgrade_risk(db_user_version=None, sql_user_version=PROJECT_DB_USER_VERSION + 1, expected_user_version=PROJECT_DB_USER_VERSION) is True

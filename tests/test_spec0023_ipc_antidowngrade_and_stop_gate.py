# Role: adapter
"""Testes TDD da Spec 0023: anti-downgrade fail-closed, fingerprint IPC, change_impact_policy e Stop Gate."""

from __future__ import annotations

import json, socket, sqlite3, subprocess
from contextlib import closing
from pathlib import Path
from typing import Any
import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters.plugin_data_paths import updater_log_path
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.project_schema_ddl import PROJECT_SCHEMA_SQL, PROJECT_SCHEMA_VERSION
from suite.services.project_db_service import project_init, project_sync_modules, project_upsert_criterion, project_upsert_spec
from suite.services.project_gate_service import evaluate_project_stop_gate
from suite.services.review_certification_service import collect_candidate_code_files
from suite.services.verification_service import process_pre_tool_gate


def _seed_store_with_versions(ws: Path, *, db_ver: int, sql_header: str, sentinel: str) -> tuple[Path, Path, bytes]:
    db_path, sql_path = ProjectDbCoreAdapter.project_db_path(ws), ProjectDbCoreAdapter.project_sql_path(ws)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.executescript(PROJECT_SCHEMA_SQL)
        conn.execute(f"PRAGMA user_version = {int(db_ver)};")
        conn.commit()
    sql_path.write_text(f"{sql_header}\nBEGIN TRANSACTION;\n-- {sentinel}\nCOMMIT;\n", encoding="utf-8", newline="\n")
    return db_path, sql_path, sql_path.read_bytes()


def test_c1_schema_user_version_header_and_legacy_compatibility(tmp_path: Path, isolated_plugin_data: Path) -> None:
    from suite.adapters.project_schema_repair_adapter import is_db_divergent_from_sql
    from suite.policies.project_schema_ddl import PROJECT_DB_USER_VERSION

    assert PROJECT_SCHEMA_VERSION == 1
    assert PROJECT_DB_USER_VERSION == 13
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_c1_ok"
    ws.mkdir()
    ProjectDbCoreAdapter.ensure_db(ws)
    sql_path = ProjectDbCoreAdapter.export_deterministic_sql(ws)
    first_line = sql_path.read_text(encoding="utf-8").splitlines()[0]
    assert "schema_version=1" in first_line
    assert "user_version=13" in first_line
    integrity = ProjectDbCoreAdapter.check_integrity(ws)
    assert integrity["ok"] is True and integrity["integrity_check"] == ["ok"]
    assert integrity["foreign_key_check"] == []
    # Header legado sem user_version continua compatível sem levantar SchemaDowngradeError
    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    sql_path.write_text("-- agent-engineering-suite project store (schema_version=1)\nBEGIN TRANSACTION;\nCOMMIT;\n", encoding="utf-8", newline="\n")
    assert isinstance(is_db_divergent_from_sql(db_path, sql_path, expected_user_version=13), bool)
    exported = ProjectDbCoreAdapter.export_deterministic_sql(ws)
    assert "user_version=13" in exported.read_text(encoding="utf-8").splitlines()[0]


def test_c1_anti_downgrade_fail_closed_preserves_sql_and_telemetry_safe(tmp_path: Path, isolated_plugin_data: Path) -> None:
    from suite.adapters.gate_telemetry_adapter import record_gate_telemetry_hit
    from suite.adapters.project_schema_repair_adapter import SchemaDowngradeError, is_db_divergent_from_sql

    cases = (
        ("both_v99", 99, "-- agent-engineering-suite project store (schema_version=1, user_version=99)"),
        ("sql_v99", 13, "-- agent-engineering-suite project store (schema_version=1, user_version=99)"),
        ("db_v99", 99, "-- agent-engineering-suite project store (schema_version=1, user_version=13)"),
    )
    for label, db_ver, header in cases:
        ws = tmp_path / f"ws_{label}"
        db_path, sql_path, orig_bytes = _seed_store_with_versions(ws, db_ver=db_ver, sql_header=header, sentinel=f"SENTINEL_{label}")
        with pytest.raises(SchemaDowngradeError):
            is_db_divergent_from_sql(db_path, sql_path, expected_user_version=13)
        with pytest.raises(SchemaDowngradeError):
            ProjectDbCoreAdapter.export_deterministic_sql(ws)
        assert sql_path.read_bytes() == orig_bytes
    ws_tel = tmp_path / "ws_both_v99"
    sql_tel = ProjectDbCoreAdapter.project_sql_path(ws_tel)
    orig_tel, log_path = sql_tel.read_bytes(), updater_log_path(isolated_plugin_data)
    before_log = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
    assert record_gate_telemetry_hit(ws_tel, "PreToolUse", "readonly_sandbox") is False
    assert sql_tel.read_bytes() == orig_tel
    delta = (log_path.read_text(encoding="utf-8") if log_path.is_file() else "")[len(before_log):].lower()
    assert len(delta.strip()) > 0
    assert any(tok in delta for tok in ("downgrade", "user_version", "schema", "gate_telemetry"))


def test_c2_ipc_fingerprint_freshness_and_stale_descriptor_fallback(isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from suite.adapters.hook_ipc_adapter import hook_ipc_descriptor_path, start_hook_ipc_server, stop_hook_ipc_server, try_dispatch_via_ipc
    from suite.adapters.hook_ipc_fingerprint_adapter import compute_suite_code_fingerprint, is_ipc_descriptor_fresh

    fp = compute_suite_code_fingerprint()
    assert isinstance(fp.get("src_root"), str) and len(fp["src_root"]) > 0
    assert fp.get("schema_user_version") == 13
    assert isinstance(fp.get("code_fingerprint"), str) and len(fp["code_fingerprint"]) == 64
    assert all(c in "0123456789abcdef" for c in fp["code_fingerprint"])
    assert compute_suite_code_fingerprint() == fp
    valid_desc = {"port": 54321, "token": "tok-abc", "pid": 1234, **fp}
    assert is_ipc_descriptor_fresh(valid_desc, expected=fp) is True
    assert is_ipc_descriptor_fresh({"port": 54321, "token": "tok-abc", "pid": 1234}, expected=fp) is False
    assert is_ipc_descriptor_fresh({**valid_desc, "code_fingerprint": "0" * 64}, expected=fp) is False
    assert is_ipc_descriptor_fresh({**valid_desc, "src_root": "/outra/arvore/src"}, expected=fp) is False
    assert is_ipc_descriptor_fresh({**valid_desc, "schema_user_version": 12}, expected=fp) is False
    assert is_ipc_descriptor_fresh({**valid_desc, "schema_user_version": True}, expected=fp) is False
    assert is_ipc_descriptor_fresh({}, expected=fp) is False
    srv = start_hook_ipc_server(lambda ev, pl: {"decision": "allow", "ev": ev, "cid": pl.get("conversationId")})
    try:
        desc_path = hook_ipc_descriptor_path()
        assert desc_path.parent == isolated_plugin_data
        assert is_ipc_descriptor_fresh(json.loads(desc_path.read_text(encoding="utf-8")), expected=fp) is True
        assert try_dispatch_via_ipc("pre-tool", {"conversationId": "c2-live"}) == {"decision": "allow", "ev": "pre-tool", "cid": "c2-live"}
    finally:
        stop_hook_ipc_server(srv)
    connect_calls: list[Any] = []
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: connect_calls.append(a))
    for bad_desc in ({**valid_desc, "code_fingerprint": "f" * 64}, {"port": 54321, "token": "tok-abc", "pid": 1234}, {**valid_desc, "src_root": "/outra/arvore/src"}):
        hook_ipc_descriptor_path().write_text(json.dumps(bad_desc), encoding="utf-8")
        assert try_dispatch_via_ipc("pre-tool", {"conversationId": "c2-stale"}) is None
    assert connect_calls == []


@settings(max_examples=20, deadline=None)
@given(
    added=st.integers(min_value=0, max_value=60), deleted=st.integers(min_value=0, max_value=60),
    prod_path=st.sampled_from(["src/app.py", "hooks.json", "tools/dev.py"]),
    test_path=st.sampled_from(["tests/test_app.py", "tests/unit/foo_test.py"]),
)
def test_c3_property_numstat_and_substantial_threshold(added: int, deleted: int, prod_path: str, test_path: str) -> None:
    from suite.policies.change_impact_policy import exceeds_substantial_change_threshold, parse_git_numstat_changed_lines

    parsed = parse_git_numstat_changed_lines(f"-\t-\tassets/logo.png\n{added}\t{deleted}\t{prod_path}\n50\t50\t{test_path}\n")
    assert "assets/logo.png" not in parsed
    assert parsed[prod_path] == added + deleted
    assert parsed[test_path] == 100
    assert exceeds_substantial_change_threshold(parsed) is ((added + deleted) >= 30)
    assert exceeds_substantial_change_threshold({test_path: 100}) is False


def test_c3_change_impact_policy_classification_and_schema_versions() -> None:
    from suite.policies.change_impact_policy import (
        exceeds_substantial_change_threshold, is_critical_runtime_config, is_dirty_tracked_file,
        is_reviewable_entrypoint_or_tool, is_schema_downgrade_risk, parse_git_numstat_changed_lines, parse_project_sql_versions,
    )

    assert parse_git_numstat_changed_lines("") == {}
    assert parse_git_numstat_changed_lines("0\t0\tsrc/a.py\n") == {"src/a.py": 0}
    assert exceeds_substantial_change_threshold({"src/app.py": 29}) is False
    assert exceeds_substantial_change_threshold({"src/app.py": 30}) is True
    assert exceeds_substantial_change_threshold({"README.md": 80}) is False
    for tracked in ("hooks.json", "package.json", "pyproject.toml", "schema.sql", "index.html", "app.css", "run.ps1", "deploy.sh", "Dockerfile", "Makefile", "src/a.py"):
        assert is_dirty_tracked_file(tracked) is True, tracked
    for ignored in ("README.md", "docs/guia.md", ".agents/project.sql", ".tmp/x.json", ""):
        assert is_dirty_tracked_file(ignored) is False, ignored
    for critical in ("hooks.json", "plugin.json", "package.json", "pyproject.toml", "migrations/01.sql"):
        assert is_critical_runtime_config(critical) is True, critical
    for non_crit in ("README.md", "tests/fixture.json", ".agents/project.sql", "src/app.py"):
        assert is_critical_runtime_config(non_crit) is False, non_crit
    for entry in ("src/index.ts", "src/lib.rs", "tools/dev.py"):
        assert is_reviewable_entrypoint_or_tool(entry) is True, entry
    for non_entry in ("tests/test_x.py", "src/app.py", "README.md"):
        assert is_reviewable_entrypoint_or_tool(non_entry) is False, non_entry
    assert parse_project_sql_versions("-- agent-engineering-suite project store (schema_version=1)\n") == (1, None)
    assert parse_project_sql_versions("-- agent-engineering-suite project store (schema_version=1, user_version=13)\n") == (1, 13)
    assert parse_project_sql_versions("-- agent-engineering-suite project store (schema_version=1, user_version=14)\n") == (1, 14)
    assert parse_project_sql_versions("") == (None, None)
    assert is_schema_downgrade_risk(db_user_version=13, sql_user_version=None, expected_user_version=13) is False
    assert is_schema_downgrade_risk(db_user_version=13, sql_user_version=13, expected_user_version=13) is False
    assert is_schema_downgrade_risk(db_user_version=13, sql_user_version=14, expected_user_version=13) is True
    assert is_schema_downgrade_risk(db_user_version=14, sql_user_version=13, expected_user_version=13) is True
    assert is_schema_downgrade_risk(db_user_version=12, sql_user_version=13, expected_user_version=13) is False


def test_c4_cross_layer_dirty_code_and_digest_for_configs_without_u7(tmp_path: Path) -> None:
    ws = tmp_path / "ws_c4"
    ws.mkdir()
    hooks_path, readme_path = ws / "hooks.json", ws / "README.md"
    hooks_path.write_text('{"hooks": []}\n', encoding="utf-8")
    readme_path.write_text("# Doc\n", encoding="utf-8")
    store = PresenceStoreAdapter()
    vstore = VerificationStoreAdapter(store)
    md_res = process_pre_tool_gate({"conversationId": "c4-md", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(readme_path), "Content": "# Doc v2\n"}}}, store=store)
    assert md_res["decision"] == "allow"
    assert vstore.get_tree_state("c4-md")["dirty_code"] is False
    new_hooks = '{"hooks": ["PreToolUse"]}\n'
    cfg_res = process_pre_tool_gate({"conversationId": "c4-cfg", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(hooks_path), "Content": new_hooks}}}, store=store)
    assert cfg_res["decision"] == "allow"
    hooks_path.write_text(new_hooks, encoding="utf-8")
    tstate, norm_hooks = vstore.get_tree_state("c4-cfg"), str(hooks_path.resolve())
    assert tstate["dirty_code"] is True
    assert norm_hooks in tstate["touched_files"]
    assert norm_hooks in collect_candidate_code_files(tstate)
    entries, digest1 = vstore.compute_candidate_entries_and_digest([str(hooks_path)])
    _, empty_digest = vstore.compute_candidate_entries_and_digest([])
    assert len(entries) == 1
    assert entries[0][0] == norm_hooks
    assert digest1 != empty_digest
    hooks_path.write_text('{"hooks": ["PreToolUse", "Stop"]}\n', encoding="utf-8")
    _, digest2 = vstore.compute_candidate_entries_and_digest([str(hooks_path)])
    assert digest2 != digest1


def test_c5_requires_independent_reviews_git_diff_stats_and_light_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from suite.adapters import git_diff_stats_adapter
    from suite.policies.agent_gate_policy import requires_independent_reviews

    assert requires_independent_reviews(["hooks.json"], []) is True
    assert requires_independent_reviews(["tools/dev.py"], []) is True
    assert requires_independent_reviews(["src/index.ts"], []) is True
    assert requires_independent_reviews(["src/app.py"], [], changed_lines_by_file={"src/app.py": 29}) is False
    assert requires_independent_reviews(["src/app.py"], [], changed_lines_by_file={"src/app.py": 30}) is True
    assert requires_independent_reviews(["tests/test_app.py"], [], changed_lines_by_file={"tests/test_app.py": 80}) is False
    repo, calls = tmp_path / "repo_c5", []
    (repo / ".git").mkdir(parents=True)

    def _fake_git(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        out = "" if "--cached" in argv else "18\t12\tsrc/app.py\n-\t-\tlogo.png\n4\t2\thooks.json\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(git_diff_stats_adapter, "run_silent", _fake_git)
    stats = git_diff_stats_adapter.measure_changed_lines_by_file(repo)
    assert stats["src/app.py"] == 30
    assert stats["hooks.json"] == 6
    assert "logo.png" not in stats
    assert any("--numstat" in cmd for cmd in calls)
    monkeypatch.setattr(git_diff_stats_adapter, "run_silent", lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, stdout="", stderr="fatal"))
    assert git_diff_stats_adapter.measure_changed_lines_by_file(repo) == {}
    ws = tmp_path / "ws_c5"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("# Role: policy\ndef calc() -> int:\n    return 1\n", encoding="utf-8")
    assert project_init(str(ws), name="c5-proj", stack="python", verify_cmd="pytest")["ok"] is True
    project_sync_modules(str(ws))
    project_upsert_spec(str(ws), spec_id="0001-done", title="Concluída", status="completed")
    ok_light, errs_light = evaluate_project_stop_gate(str(ws), active_spec_id=None)
    assert ok_light is True and errs_light == []
    project_upsert_spec(str(ws), spec_id="0002-wip", title="Rascunho", status="draft")
    project_upsert_criterion(str(ws), criterion_id="wip-c1", spec_id="0002-wip", given_when_then="G W T", status="pending")
    ok_draft, errs_draft = evaluate_project_stop_gate(str(ws), active_spec_id=None)
    assert ok_draft is True and errs_draft == []
    ok_draft_explicit, errs_draft_explicit = evaluate_project_stop_gate(str(ws), active_spec_id="0002-wip")
    assert ok_draft_explicit is False and any("0002-wip" in err and "draft" in err for err in errs_draft_explicit)
    project_upsert_spec(str(ws), spec_id="0002-wip", title="Ativa", status="active")
    ok_active, errs_active = evaluate_project_stop_gate(str(ws), active_spec_id=None)
    assert ok_active is False and any("spec_vision_links" in err or "0002-wip" in err for err in errs_active)

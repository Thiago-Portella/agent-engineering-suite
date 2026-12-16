# Role: adapter
"""Testes TDD (Spec 0016): auto-reparo de schema, fail-open visível e calibração do Stop Gate."""

from __future__ import annotations

import io, json, os, re, sqlite3, time
from contextlib import closing
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

from suite.adapters.jit_notes_state_adapter import JitNotesStateAdapter
from suite.adapters.plugin_data_paths import updater_log_path
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers import hook_dispatcher
from suite.policies.agent_gate_policy import requires_independent_reviews
from suite.policies.context_mvi_policy import format_session_start_hint
from suite.policies.hook_response_policy import extract_injected_messages
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.project_db_service import (
    project_init, project_sync_modules, project_upsert_criterion, project_upsert_spec, project_upsert_vision,
)
from suite.services.project_gate_service import evaluate_project_stop_gate
from suite.services.review_certification_service import submit_review_verdict
from suite.services.session_lifecycle_service import MVI_STOP_GUARD_REASON


def _seed_legacy_obsolete_db(db_path: Path, sql_path: Path) -> None:
    """Cria project.db obsoleto (v1, sem domain_scope) com mtime MAIS RECENTE que project.sql."""
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)
    db_path.unlink(missing_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.executescript(
            "CREATE TABLE specs (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft');"
            "INSERT INTO specs (id, title, status) VALUES ('legacy-s', 'Legacy', 'active');"
            "PRAGMA user_version = 1;"
        )
        conn.commit()
    newer = max(sql_path.stat().st_mtime, time.time()) + 120.0
    os.utime(db_path, (newer, newer))


def test_c1_schema_repair_by_hash_and_version_with_plugin_data_backup(
    tmp_path: Path, isolated_plugin_data: Path
) -> None:
    from suite.adapters.project_schema_repair_adapter import (
        ensure_schema_synced_with_repair, is_db_divergent_from_sql,
    )

    ws = tmp_path / "ws_c1"
    ws.mkdir()
    assert project_init(str(ws), name="c1-proj", stack="python", verify_cmd="pytest")["ok"] is True
    project_upsert_spec(
        str(ws), spec_id="0016-s1", title="Auto Reparo", domain_scope="project-db-repair", status="active"
    )
    db_path, sql_path = ProjectDbCoreAdapter.project_db_path(ws), ProjectDbCoreAdapter.project_sql_path(ws)
    _seed_legacy_obsolete_db(db_path, sql_path)
    assert db_path.stat().st_mtime > sql_path.stat().st_mtime
    assert is_db_divergent_from_sql(db_path, sql_path, 13) is True

    before_agents = sorted(p.name for p in (ws / ".agents").iterdir())
    res_ro = ProjectDbCoreAdapter.execute_readonly_query(
        ws, "SELECT id, domain_scope FROM specs WHERE id = ?", params=("0016-s1",)
    )
    assert res_ro["ok"] is True and res_ro["rows"] == [{"id": "0016-s1", "domain_scope": "project-db-repair"}]
    assert sorted(p.name for p in (ws / ".agents").iterdir()) == before_agents

    repaired = ensure_schema_synced_with_repair(db_path, sql_path, 13)
    assert repaired is True
    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        user_ver = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        spec_row = conn.execute("SELECT id, domain_scope FROM specs WHERE id = '0016-s1'").fetchone()
        integrity = [str(r[0]) for r in conn.execute("PRAGMA integrity_check;").fetchall()]
        fk_issues = conn.execute("PRAGMA foreign_key_check;").fetchall()
    assert user_ver == 13
    assert spec_row is not None and spec_row["domain_scope"] == "project-db-repair"
    assert integrity == ["ok"] and fk_issues == []
    backup_dir = isolated_plugin_data / "project_db_backups"
    assert backup_dir.is_dir() and any(backup_dir.glob("*.db"))
    assert not any("backup" in p.name.lower() for p in (ws / ".agents").iterdir())
    assert is_db_divergent_from_sql(db_path, sql_path, 13) is False


@pytest.mark.parametrize("event_name", ["pre-tool", "stop", "session-start", "pre-invocation", "post-tool"])
def test_c2_visible_fail_open_warning_on_internal_hook_error(
    event_name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom(_ev: str, _payload: dict) -> dict:
        raise RuntimeError("boom interno")

    conv_id = f"c16-err-{event_name}"
    monkeypatch.setattr(hook_dispatcher, "try_remote_hook_dispatch", lambda _e, _p: None)
    monkeypatch.setattr(hook_dispatcher, "dispatch_hook_event", _boom)
    monkeypatch.setattr(hook_dispatcher.sys, "stdin", io.StringIO(json.dumps({"conversationId": conv_id})))

    rc = hook_dispatcher.main([event_name])
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert rc == 0
    assert "systemMessage" not in out
    assert "[hook_dispatcher]" in captured.err and "boom interno" in captured.err
    log_text = updater_log_path().read_text(encoding="utf-8")
    assert "[SUITE-HOOK-WARNING]" in log_text and "boom interno" in log_text
    if event_name in {"session-start", "pre-invocation"}:
        assert set(out.keys()) == {"injectSteps"}
        sys_msg = "\n".join(extract_injected_messages(out))
        assert "[SUITE-HOOK-WARNING]" in sys_msg and event_name in sys_msg and "boom interno" in sys_msg
        assert JitNotesStateAdapter().drain_pending_jit_context(conv_id) == []
    else:
        assert out == ({} if event_name == "post-tool" else {"decision": "allow"})
        inv = dispatch_hook_event("pre-invocation", {"conversationId": conv_id})
        assert set(inv.keys()) == {"injectSteps"}
        drained = "\n".join(extract_injected_messages(inv))
        assert "[SUITE-HOOK-WARNING]" in drained and event_name in drained and "boom interno" in drained


def _seed_dual_spec_workspace(ws: Path) -> Path:
    (ws / "src").mkdir(parents=True, exist_ok=True)
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    mod = ws / "src" / "mod_0.py"
    mod.write_text("# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (ws / "src" / "consumer.py").write_text("# Role: service\ndef run() -> int:\n    return 1\n", encoding="utf-8")
    (ws / "tests" / "test_mod.py").write_text("# Role: adapter\ndef test_m() -> None:\n    assert 1 == 1\n", encoding="utf-8")
    assert project_init(str(ws), name="dual-spec", stack="python", verify_cmd="pytest")["ok"] is True
    project_sync_modules(str(ws))
    project_upsert_vision(str(ws), item_id="v-cur", milestone="m1", domain="core", title="Atual", status="live")
    project_upsert_vision(str(ws), item_id="v-old", milestone="m0", domain="legacy", title="Antiga", status="planned")
    project_upsert_spec(
        str(ws), spec_id="spec-cur", title="Atual", domain_scope="cur-scope", vision_item_ids=["v-cur"],
        rejected_alternatives=["Alternativa manual descartada por custo"], status="active",
    )
    project_upsert_criterion(
        str(ws), criterion_id="cur-c1", spec_id="spec-cur", given_when_then="Dado atual, E2E verde",
        status="verified_e2e", entry_point="src/consumer.py", e2e_evidence="tests/test_mod.py", vision_item_id="v-cur",
    )
    store = PresenceStoreAdapter()
    store.upsert_session("seed-root", str(ws), str(ws), "m", "cur", "ACTIVE", 10.0)
    store.upsert_session("seed-rev", str(ws), str(ws), "m", "", "ACTIVE", 11.0, explicit_role="spec-reviewer")
    vstore = VerificationStoreAdapter(store)
    vstore.mark_tree_dirty("seed-root", str(mod), is_new_file=False, repo_root=str(ws))
    _, digest = vstore.compute_candidate_entries_and_digest([str(mod)])
    vstore.mark_tree_verified("seed-root", "pytest", digest)
    verifs = [
        {"kind": "criterion", "target_id": "cur-c1", "writer_ref": "src/mod_0.py:2", "consumer_ref": "src/consumer.py:2",
         "test_ref": "tests/test_mod.py:2", "outcome": "fulfilled_full", "notes": "Fluxo real completo de cur-c1."},
        {"kind": "vision", "target_id": "v-cur", "writer_ref": "src/mod_0.py:2", "consumer_ref": "src/consumer.py:2",
         "test_ref": "tests/test_mod.py:2", "outcome": "fulfilled_full", "notes": "Visão v-cur validada em disco."},
    ]
    ev = {"reachability": ["src/consumer.py -> src/mod_0.py"], "orphans_checked": True, "vision_alignment": "Alinhado ao objetivo principal v-cur", "e2e_evidence": "tests/test_mod.py validou o fluxo"}
    ok_rev = submit_review_verdict(
        str(ws), "seed-rev", "spec-reviewer", "APPROVED", summary="Spec atual aprovada",
        spec_id="spec-cur", evidence=ev, verifications=verifs,
    )
    assert ok_rev["ok"] is True, ok_rev
    project_upsert_spec(
        str(ws), spec_id="spec-old", title="Antiga", domain_scope="legacy-scope", vision_item_ids=["v-old"],
        rejected_alternatives=["Alternativa legada descartada"], status="active",
    )
    project_upsert_criterion(
        str(ws), criterion_id="old-c1", spec_id="spec-old", given_when_then="Dado antigo, pendente", status="pending"
    )
    return mod


def test_c3_active_spec_scoping_and_light_mode_without_exempting_verify(tmp_path: Path) -> None:
    ws = tmp_path / "ws_c3"
    mod = _seed_dual_spec_workspace(ws)

    ok_cur, errs_cur = evaluate_project_stop_gate(str(ws), active_spec_id="spec-cur")
    assert ok_cur is True and errs_cur == []

    ok_all, errs_all = evaluate_project_stop_gate(str(ws))
    assert ok_all is False and any("spec-old" in err or "old-c1" in err for err in errs_all)

    dispatch_hook_event("session-start", {"conversationId": "light-c3", "workspacePaths": [str(ws)], "lastUserInput": "Ajuste"})
    updated = "# Role: policy\ndef calc(x: int) -> int:\n    return x + 2\n"
    assert dispatch_hook_event("pre-tool", {"conversationId": "light-c3", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(mod), "Content": updated, "Overwrite": True}}})["decision"] == "allow"
    mod.write_text(updated, encoding="utf-8")
    blocked_dirty = dispatch_hook_event("stop", {"conversationId": "light-c3", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
    assert blocked_dirty["decision"] == "continue" and "VERIFICAÇÃO" in blocked_dirty["reason"]

    vstore = VerificationStoreAdapter()
    _, digest = vstore.compute_candidate_entries_and_digest([str(mod)])
    vstore.mark_tree_verified("light-c3", "pytest", digest)
    after_verify = dispatch_hook_event("stop", {"conversationId": "light-c3", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
    assert after_verify["decision"] == "allow"


@given(
    sub=st.sampled_from(["auth", "security", "crypto", "hook_dispatcher", "billing", "core"]),
    name=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=2, max_size=10).filter(lambda s: s[0].isalpha()),
)
def test_c4_property_tests_paths_are_never_sensitive(sub: str, name: str) -> None:
    from suite.policies.sensitive_path_policy import DEFAULT_SENSITIVE_PATHS, is_sensitive_production_path

    assert is_sensitive_production_path(f"tests/{sub}/test_{name}.py", DEFAULT_SENSITIVE_PATHS) is False
    assert is_sensitive_production_path(f"tests/test_{sub}_{name}.py", ("auth", "billing", sub)) is False


def test_c4_configurable_sensitive_paths_in_light_mode(tmp_path: Path) -> None:
    from suite.policies.sensitive_path_policy import (
        DEFAULT_SENSITIVE_PATHS, is_sensitive_production_path, normalize_sensitive_paths,
    )

    assert len(DEFAULT_SENSITIVE_PATHS) >= 1
    assert is_sensitive_production_path("src/auth/login.py") is True
    assert is_sensitive_production_path("src/suite/controllers/hook_dispatcher.py") is True
    assert is_sensitive_production_path("src/dashboard/view.py") is False
    assert is_sensitive_production_path("tests/test_auth.py") is False
    assert normalize_sensitive_paths(["billing", " custom_core ", ""]) == ["billing", "custom_core"]
    assert requires_independent_reviews(["src/auth/login.py"], []) is True
    assert requires_independent_reviews(["src/mod_0.py"], []) is False

    ws = tmp_path / "ws_c4"
    ws.mkdir()
    res = project_init(str(ws), name="sens-demo", stack="python", sensitive_paths=["billing_core"])
    assert res["ok"] is True
    q = ProjectDbCoreAdapter.execute_readonly_query(ws, "SELECT value FROM project_meta WHERE key = 'sensitive_paths'")
    assert q["rows"] and json.loads(q["rows"][0]["value"]) == ["billing_core"]
    assert requires_independent_reviews(["src/billing_core/calc.py"], [], sensitive_paths=["billing_core"]) is True
    assert requires_independent_reviews(["src/auth/login.py"], [], sensitive_paths=["billing_core"]) is False


def test_c5_async_wait_disarmed_on_child_stop_and_subsequent_non_wait_tool(tmp_path: Path) -> None:
    ws = tmp_path / "ws_c5"
    (ws / "src").mkdir(parents=True)
    mod = ws / "src" / "flow_policy.py"
    code, ws_l = "# Role: policy\ndef step(v: int) -> int:\n    return v + 1\n", [str(ws)]

    dispatch_hook_event("session-start", {"conversationId": "orch-c5", "workspacePaths": ws_l, "lastUserInput": "Async"})
    assert dispatch_hook_event("pre-tool", {"conversationId": "orch-c5", "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(mod), "Content": code}}})["decision"] == "allow"
    mod.write_text(code, encoding="utf-8")

    dispatch_hook_event("pre-tool", {"conversationId": "orch-c5", "workspacePaths": ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder"}}})
    dispatch_hook_event("session-start", {"conversationId": "child-c5", "workspacePaths": ws_l, "lastUserInput": ""})
    assert dispatch_hook_event("stop", {"conversationId": "child-c5", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})["decision"] == "allow"
    blocked_after_child = dispatch_hook_event("stop", {"conversationId": "orch-c5", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
    assert blocked_after_child["decision"] == "continue"

    hooks_cfg = json.loads((Path(__file__).resolve().parents[1] / "hooks.json").read_text(encoding="utf-8"))
    pre_matcher = str(hooks_cfg["agent-engineering-suite"]["PreToolUse"][0]["matcher"])
    follow_tools = (
        {"name": "run_command", "args": {"CommandLine": "git status"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": "suite_status", "Arguments": {}}},
    )
    for follow_tool in follow_tools:
        assert re.fullmatch(pre_matcher, str(follow_tool["name"])) is not None
        dispatch_hook_event("pre-tool", {"conversationId": "orch-c5", "workspacePaths": ws_l, "toolCall": {"name": "schedule", "args": {"DurationSeconds": 30}}})
        dispatch_hook_event("pre-tool", {"conversationId": "orch-c5", "workspacePaths": ws_l, "toolCall": follow_tool})
        blocked_after_tool = dispatch_hook_event("stop", {"conversationId": "orch-c5", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
        assert blocked_after_tool["decision"] == "continue"


def test_c6_legacy_context_hints_point_to_project_db() -> None:
    hint = format_session_start_hint("missing")
    assert ".agents/project.db" in hint and ("project_init" in hint or "context-setup" in hint) and "context-manager" not in hint
    assert ".agents/context/" not in hint
    assert ".agents/project.db" in MVI_STOP_GUARD_REASON and ("project_init" in MVI_STOP_GUARD_REASON or "context-setup" in MVI_STOP_GUARD_REASON) and "context-manager" not in MVI_STOP_GUARD_REASON
    assert ".agents/context/" not in MVI_STOP_GUARD_REASON

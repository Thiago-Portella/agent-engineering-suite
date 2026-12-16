# Role: adapter
"""Testes TDD da política de catálogo/hint, serviço workspace_doctor (com efficacy_telemetry) e SessionStart."""

import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

import suite.adapters.workspace_session_adapter as session_adapter
import suite.policies.context_mvi_policy as mvi_policy
import suite.services.workspace_doctor_service as doctor_service
from suite.controllers.mcp_server import dispatch_mcp_tool
from suite.controllers.suite_cli import main as cli_main
from suite.policies.context_mvi_policy import audit_plugin_catalog_sync, format_session_start_hint
from suite.policies.hook_response_policy import extract_injected_messages
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.project_db_service import project_init
from suite.services.workspace_doctor_service import workspace_doctor

FULL_10_AGENTS = {
    "orchestrator", "coder", "test-engineer", "doc-writer", "context-scout",
    "external-scout", "task-manager", "security-reviewer", "spec-reviewer", "telemetry-reviewer",
}
FULL_15_SKILLS = {
    "closed-loop-engineering", "mcp-telemetry-architect", "github-init", "github-release-self-updater",
    "context-discovery", "context-setup", "external-research", "task-breakdown", "parallel-execution",
    "test-generation", "code-execution", "debugger", "security-review", "update-plugin", "smart-commit-worktrees",
}


def _run_cli_inproc(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    rc = cli_main(args)
    assert rc in {0, 1}
    return rc, json.loads(capsys.readouterr().out)


def test_validate_mvi_context_valid_exact_boundary_and_codebase_refs() -> None:
    """Confirma aposentadoria de validate_mvi_context/collect_mvi_workspace e catálogo 10/15/30 válido."""
    assert not hasattr(mvi_policy, "validate_mvi_context")
    assert not hasattr(session_adapter, "collect_mvi_workspace")
    assert len(FULL_10_AGENTS) == 10 and "context-manager" not in FULL_10_AGENTS
    assert len(FULL_15_SKILLS) == 15

    rules_ok = f"Agentes: {', '.join(sorted(FULL_10_AGENTS))}. 30 MCP nativas."
    orch_ok = f"Subagentes: {', '.join(sorted(FULL_10_AGENTS - {'orchestrator'}))}."
    manifest_ok = {"description": "Suíte com 10 agentes, 15 skills e 30 ferramentas nativas."}
    readme_ok = f"10 agentes: {', '.join(sorted(FULL_10_AGENTS))}. 15 skills: {', '.join(sorted(FULL_15_SKILLS))}. 30 ferramentas."
    res = audit_plugin_catalog_sync(FULL_10_AGENTS, FULL_15_SKILLS, rules_ok, orch_ok, manifest_ok, readme_ok, tool_count=30)
    assert res["ok"] is True
    assert res["violations"] == []


def test_validate_mvi_context_detects_line_limit_header_nav_and_codebase_violations() -> None:
    """Valida todas as violações de sincronia do catálogo 10/15/30 e todos os estados do hint."""
    rules_full = f"Agentes: {', '.join(sorted(FULL_10_AGENTS))}. 30 MCP nativas."
    orch_full = f"Subagentes: {', '.join(sorted(FULL_10_AGENTS - {'orchestrator'}))}."
    manifest_full = {"description": "Suíte com 10 agentes, 15 skills e 30 ferramentas nativas."}
    readme_full = f"10 agentes: {', '.join(sorted(FULL_10_AGENTS))}. 15 skills: {', '.join(sorted(FULL_15_SKILLS))}. 30 ferramentas."

    miss_rules = audit_plugin_catalog_sync(FULL_10_AGENTS, FULL_15_SKILLS, rules_full.replace("doc-writer", ""), orch_full, manifest_full, readme_full, tool_count=30)
    assert miss_rules["ok"] is False
    assert any("doc-writer" in v and "rules/AGENTS.md" in v for v in miss_rules["violations"])

    miss_orch = audit_plugin_catalog_sync(FULL_10_AGENTS, FULL_15_SKILLS, rules_full, orch_full.replace("spec-reviewer", ""), manifest_full, readme_full, tool_count=30)
    assert miss_orch["ok"] is False
    assert any("spec-reviewer" in v and "orchestrator.md" in v for v in miss_orch["violations"])

    miss_readme = audit_plugin_catalog_sync(FULL_10_AGENTS, FULL_15_SKILLS, rules_full, orch_full, manifest_full, readme_full.replace("context-setup", ""), tool_count=30)
    assert miss_readme["ok"] is False
    assert any("context-setup" in v and "README.md" in v for v in miss_readme["violations"])

    bad_counts = audit_plugin_catalog_sync(
        FULL_10_AGENTS, FULL_15_SKILLS, rules_full.replace("30 MCP", "29 MCP"), orch_full,
        {"description": "Suíte com 11 agentes, 14 skills e 29 ferramentas."},
        readme_full.replace("30 ferramentas", "29 ferramentas"), tool_count=30,
    )
    assert bad_counts["ok"] is False
    joined_counts = " | ".join(bad_counts["violations"])
    assert "10 agente" in joined_counts
    assert "15 skill" in joined_counts
    assert "30 ferramenta" in joined_counts
    assert "30 mcp" in joined_counts
    assert len(bad_counts["violations"]) == 5

    legacy_hint = format_session_start_hint("legacy_unmigrated")
    assert "project_migrate_legacy" in legacy_hint and "context-manager" not in legacy_hint
    missing_hint = format_session_start_hint("missing")
    assert "project_init" in missing_hint and "context-setup" in missing_hint and "context-manager" not in missing_hint


@settings(max_examples=20, deadline=None)
@given(
    status=st.sampled_from(["ok", "sqlite_first", "missing", "legacy_unmigrated", "invalid", "  MISSING  ", ""]),
    presence_db_ok=st.booleans(),
    venv_ready=st.booleans(),
)
def test_property_validate_mvi_context_line_and_header_invariants(
    status: str, presence_db_ok: bool, venv_ready: bool
) -> None:
    """Propriedade: hint de SessionStart é de 1 linha, determinístico e livre de context-manager."""
    hint = format_session_start_hint(status, presence_db_ok=presence_db_ok, venv_ready=venv_ready)
    needs_hint = (status.strip().lower() in {"missing", "legacy_unmigrated", "invalid"}) or (not presence_db_ok) or (not venv_ready)
    assert (hint != "") is needs_hint
    assert "\n" not in hint
    assert "context-manager" not in hint
    assert (not needs_hint) or hint.startswith("[SUITE-HINT]")


def test_audit_plugin_catalog_sync_positive_and_negative_cases() -> None:
    agents = {"orchestrator", "coder", "test-engineer"}
    skills = {"context-setup", "smart-commit-worktrees"}
    rules_ok = "Agentes: orchestrator, coder, test-engineer. 30 MCP nativas."
    orch_ok = "Delegue para coder e test-engineer."
    manifest_ok = {"description": "Suíte com 3 agentes, 2 skills e 30 ferramentas nativas."}
    readme_ok = "3 agentes: orchestrator, coder, test-engineer. 2 skills: context-setup, smart-commit-worktrees. 30 ferramentas."

    ok_res = audit_plugin_catalog_sync(agents, skills, rules_ok, orch_ok, manifest_ok, readme_ok, tool_count=30)
    assert ok_res["ok"] is True
    assert ok_res["violations"] == []
    bad_tools = audit_plugin_catalog_sync(agents, skills, rules_ok, orch_ok, manifest_ok, readme_ok, tool_count=29)
    assert bad_tools["ok"] is False
    assert len(bad_tools["violations"]) == 3
    bad_res = audit_plugin_catalog_sync(
        agents, skills, "Agentes: orchestrator, coder. 16 MCP.", "Delegue apenas para coder.",
        {"description": "Suíte com 2 agentes, 1 skill e 16 ferramentas."},
        "Agents: orchestrator, coder. Skills: context-setup. 16 ferramentas.", tool_count=30,
    )
    assert bad_res["ok"] is False
    joined = " | ".join(bad_res["violations"])
    assert "test-engineer" in joined
    assert "smart-commit-worktrees" in joined
    assert "30" in joined
    assert len(bad_res["violations"]) >= 7
    assert format_session_start_hint("ok", presence_db_ok=True, venv_ready=True) == ""
    for kwargs, expected_token in (
        ({"mvi_status": "missing"}, "inicialize .agents/project.db via project_init / context-setup"),
        ({"mvi_status": "legacy_unmigrated"}, "project_migrate_legacy"),
        ({"mvi_status": "invalid"}, "project_migrate_legacy"),
        ({"mvi_status": "ok", "presence_db_ok": False}, "presence_mesh.db"),
        ({"mvi_status": "ok", "venv_ready": False}, "bootstrap-venv"),
    ):
        hint = format_session_start_hint(**kwargs)
        assert hint != "" and "context-manager" not in hint
        assert "\n" not in hint
        assert expected_token in hint


def test_workspace_doctor_states_and_cli_mcp_parity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def healthy_venv() -> dict[str, Any]:
        return {"venv": {"ready": True}, "active_python": "py", "version": "1.0"}

    missing_db = tmp_path / "clean_presence.db"
    monkeypatch.setattr(doctor_service, "get_suite_status", healthy_venv)
    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: missing_db)

    before_items = set(tmp_path.iterdir())
    no_mvi = workspace_doctor(str(tmp_path))
    assert set(tmp_path.iterdir()) == before_items
    assert {"mvi", "venv", "tmp_expired", "presence_db", "project_db", "gate_telemetry", "efficacy_telemetry", "severity", "ok"} <= set(no_mvi.keys())
    assert no_mvi["mvi"]["present"] is False and no_mvi["mvi"]["status"] == "missing"
    assert no_mvi["efficacy_telemetry"]["specs_audited"] == 0 and no_mvi["severity"] == "warning" and no_mvi["ok"] is True
    rc_no_mvi, cli_no_mvi = _run_cli_inproc(["doctor", "--workspace", str(tmp_path)], capsys)
    assert rc_no_mvi == 0 and dispatch_mcp_tool("workspace_doctor", {"workspace": str(tmp_path)}) == cli_no_mvi

    # Legado .agents/context/ sem .agents/project.db sinaliza legacy_unmigrated sem rodar validador aposentado
    ctx_dir = tmp_path / ".agents" / "context"
    ctx_dir.mkdir(parents=True)
    (ctx_dir / "navigation.md").write_text("# Legacy sem cabecalho\n", encoding="utf-8")
    legacy_res = workspace_doctor(str(tmp_path))
    assert legacy_res["mvi"]["status"] == "legacy_unmigrated" and legacy_res["mvi"]["ok"] is True
    assert legacy_res["severity"] == "warning" and legacy_res["ok"] is True
    assert any("project_migrate_legacy" in rec for rec in legacy_res["recommendations"])
    assert dispatch_mcp_tool("workspace_doctor", {"workspace": str(tmp_path)}) == _run_cli_inproc(["doctor", "--workspace", str(tmp_path)], capsys)[1]

    # Inicialização SQLite-first eleva o workspace para healthy com efficacy_telemetry presente
    assert project_init(str(tmp_path), name="doctor-demo", stack="python")["ok"] is True
    sqlite_res = workspace_doctor(str(tmp_path))
    assert sqlite_res["mvi"]["status"] == "sqlite_first" and sqlite_res["mvi"]["ok"] is True
    assert sqlite_res["severity"] == "healthy" and sqlite_res["ok"] is True
    assert sqlite_res["efficacy_telemetry"]["first_pass_approval_rate"] == {"spec-reviewer": None, "security-reviewer": None}

    monkeypatch.setattr(doctor_service, "get_suite_status", lambda: {"venv": {"ready": False}, "active_python": "", "version": "0"})
    bad_venv = workspace_doctor(str(tmp_path))
    assert bad_venv["venv"]["ok"] is False and bad_venv["severity"] == "error" and bad_venv["ok"] is False
    assert bad_venv["mvi"]["status"] == "sqlite_first"
    monkeypatch.setattr(doctor_service, "get_suite_status", healthy_venv)

    corrupt_db = tmp_path / "corrupt_presence.db"
    corrupt_db.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_HEADER_BYTES")
    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: corrupt_db)
    mcp_bad_db = dispatch_mcp_tool("workspace_doctor", {"workspace": str(tmp_path)})
    rc_bad_db, cli_bad_db = _run_cli_inproc(["doctor", "--workspace", str(tmp_path)], capsys)
    assert rc_bad_db == 1 and mcp_bad_db == cli_bad_db
    assert mcp_bad_db["presence_db"]["exists"] is True and mcp_bad_db["presence_db"]["ok"] is False
    assert mcp_bad_db["severity"] == "error" and mcp_bad_db["ok"] is False


def test_session_start_hook_mvi_hint_and_empty_workspace_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: tmp_path / "clean_presence.db")
    assert dispatch_hook_event("session-start", {"conversationId": "c-empty", "workspacePaths": []}) == {}
    missing_out = dispatch_hook_event("session-start", {"conversationId": "c1", "workspacePaths": [str(tmp_path)]})
    assert set(missing_out.keys()) == {"injectSteps"} and "systemMessage" not in missing_out and "additionalContext" not in missing_out
    missing_msgs = extract_injected_messages(missing_out)
    assert len(missing_msgs) == 1 and "\n" not in missing_msgs[0]
    missing_msg = missing_msgs[0]
    assert ".agents/project.db" in missing_msg and "project_init" in missing_msg and "context-setup" in missing_msg and "context-manager" not in missing_msg

    ctx_dir = tmp_path / ".agents" / "context"
    ctx_dir.mkdir(parents=True)
    (ctx_dir / "navigation.md").write_text("# Legacy\n", encoding="utf-8")
    legacy_out = dispatch_hook_event("session-start", {"conversationId": "c2", "workspacePaths": [str(tmp_path)]})
    assert set(legacy_out.keys()) == {"injectSteps"} and "systemMessage" not in legacy_out and "additionalContext" not in legacy_out
    legacy_msg = "\n".join(extract_injected_messages(legacy_out))
    legacy_hints = [ln for ln in legacy_msg.splitlines() if ln.startswith("[SUITE-HINT]")]
    assert len(legacy_hints) == 1 and "project_migrate_legacy" in legacy_hints[0] and "context-manager" not in legacy_hints[0]

    assert project_init(str(tmp_path), name="hook-demo", stack="python")["ok"] is True
    healthy_out = dispatch_hook_event("session-start", {"conversationId": "c3", "workspacePaths": [str(tmp_path)]})
    assert set(healthy_out.keys()) <= {"injectSteps"} and "systemMessage" not in healthy_out and "additionalContext" not in healthy_out
    assert "project_migrate_legacy" not in "\n".join(extract_injected_messages(healthy_out))


def test_clean_cut_project_db_passes_mvi_detector_stop_guard_and_doctor(fast_git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from suite.adapters.verification_store_adapter import VerificationStoreAdapter
    from suite.services.session_lifecycle_service import evaluate_mvi_stop_guard

    monkeypatch.setattr(doctor_service, "get_suite_status", lambda: {"venv": {"ready": True}, "active_python": "py", "version": "1.0"})
    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: fast_git_repo / ".tmp" / "clean_presence.db")
    project_init(str(fast_git_repo), name="clean-cut", stack="python")
    assert not (fast_git_repo / ".agents" / "context").exists()
    assert session_adapter.has_mvi_context_dir(str(fast_git_repo)) is True
    assert doctor_service.build_session_start_workspace_hint([str(fast_git_repo)]) == ""
    doc = workspace_doctor(str(fast_git_repo))
    assert doc["mvi"]["status"] == "sqlite_first" and doc["mvi"]["ok"] is True and doc["severity"] == "healthy"
    assert doc["efficacy_telemetry"]["specs_audited"] == 0 and doc["efficacy_telemetry"]["blocking_gaps"] == {"open": 0, "resolved": 0}
    VerificationStoreAdapter().mark_tree_dirty("cc-doc", str(fast_git_repo / "src" / "a.py"))
    VerificationStoreAdapter().mark_tree_verified("cc-doc", "pytest", "ok")
    assert evaluate_mvi_stop_guard({"conversationId": "cc-doc", "workspacePaths": [str(fast_git_repo)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}

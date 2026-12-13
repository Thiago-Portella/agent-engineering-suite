# Role: adapter
"""Testes TDD da política MVI, auditoria de catálogo, serviço workspace_doctor e hook session-start."""

import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import suite.adapters.workspace_session_adapter as session_adapter
import suite.services.workspace_doctor_service as doctor_service
from suite.controllers.mcp_server import dispatch_mcp_tool
from suite.controllers.suite_cli import main as cli_main
from suite.policies.context_mvi_policy import audit_plugin_catalog_sync, format_session_start_hint, validate_mvi_context
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.workspace_doctor_service import workspace_doctor

VALID_HEADER = "<!-- Context: core | Priority: high | Version: 1.0 | Updated: 2026-12-02 -->"


def _run_cli_inproc(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    rc = cli_main(args)
    assert rc in {0, 1}
    return rc, json.loads(capsys.readouterr().out)


def _codes(report: dict[str, Any]) -> set[str]:
    return {item["code"] for item in report["violations"]}


def test_validate_mvi_context_valid_exact_boundary_and_codebase_refs() -> None:
    nav_md = (
        f"{VALID_HEADER}\n# Navigation\n- [Architecture](architecture.md)\n- [Guide](guides/setup.md#intro)\n"
        "## Overview\n- `src/not_in_refs.py`\n#### Codebase References\n- `src/deep_ignored.py`\n"
        "## Codebase References\n- `src/app.py`\n- `src/mod/x.py:10-20`\n- `README.md`\n"
        "- `pytest -q tests/`\n- `token_sem_barra`\n## Next Section\n- `src/after_refs_ignored.py`\n"
    )
    arch_lines = [VALID_HEADER, "# Architecture"] + [f"Linha {i}" for i in range(197)]
    assert len(arch_lines) == 199
    files_map = {
        ".agents/context/navigation.md": nav_md,
        ".agents/context/architecture.md": "\n".join(arch_lines) + "\n",
        ".agents/context/guides/setup.md": f"{VALID_HEADER}\n# Setup\n",
    }
    existing = set(files_map.keys()) | {"src/app.py", "src/mod/x.py", "README.md"}
    res = validate_mvi_context(files_map, existing, max_lines=200)
    assert res["ok"] is True
    assert res["file_count"] == 3
    assert res["violations"] == []
    assert sorted(res["checked_files"]) == sorted(files_map.keys())


def test_validate_mvi_context_detects_line_limit_header_nav_and_codebase_violations() -> None:
    exact_200 = "\n".join([VALID_HEADER] + [f"L{i}" for i in range(199)]) + "\n"
    assert len(exact_200.splitlines()) == 200
    no_header = "# Sem metadados\nL2\nL3\nL4\nL5\n" + VALID_HEADER + "\n"
    nav_broken = (
        f"{VALID_HEADER}\n# Navigation\n- [Existe](ok.md)\n- [Falta](missing_doc.md)\n"
        "- [Escapa](../../../outside.md)\n## Codebase References\n- `src/real.py`\n"
        "### Subseção Interna\n- `src/ghost.py:1-5`\n- `ghost_root.md`\n- `src/noext_ghost`\n- `../escape.py`\n"
    )
    files_map = {
        ".agents/context/navigation.md": nav_broken,
        ".agents/context/ok.md": exact_200,
        ".agents/context/no_header.md": no_header,
    }
    res = validate_mvi_context(files_map, set(files_map.keys()) | {"src/real.py"}, max_lines=200)
    assert res["ok"] is False
    assert res["file_count"] == 3
    codes = _codes(res)
    assert "line_limit_exceeded" in codes
    assert "missing_header" in codes
    assert "broken_navigation_ref" in codes
    assert "broken_codebase_ref" in codes
    assert len([v for v in res["violations"] if v["code"] == "broken_navigation_ref"]) == 2
    assert len([v for v in res["violations"] if v["code"] == "broken_codebase_ref"]) == 4

    empty_res = validate_mvi_context({}, set(), max_lines=200)
    assert empty_res["ok"] is True
    assert empty_res["file_count"] == 0
    assert empty_res["violations"] == []
    assert empty_res["checked_files"] == []


@settings(max_examples=20, deadline=None)
@given(max_lines=st.integers(min_value=5, max_value=40), extra_lines=st.integers(min_value=0, max_value=50), include_header=st.booleans())
def test_property_validate_mvi_context_line_and_header_invariants(max_lines: int, extra_lines: int, include_header: bool) -> None:
    first_line = VALID_HEADER if include_header else "# Sem cabeçalho"
    body_lines = [first_line] + [f"item {i}" for i in range(extra_lines)]
    total_lines = len(body_lines)
    res = validate_mvi_context(
        {".agents/context/doc.md": "\n".join(body_lines) + "\n"},
        {".agents/context/doc.md"},
        max_lines=max_lines,
    )
    codes = _codes(res)
    assert ("line_limit_exceeded" in codes) is (total_lines >= max_lines)
    assert ("missing_header" in codes) is (not include_header)
    assert res["ok"] is (total_lines < max_lines and include_header)


def test_audit_plugin_catalog_sync_positive_and_negative_cases() -> None:
    agents = {"orchestrator", "coder", "test-engineer"}
    skills = {"context-setup", "smart-commit-worktrees"}
    rules_ok = "Agentes: orchestrator, coder, test-engineer. 18 MCP nativas."
    orch_ok = "Delegue para coder e test-engineer."
    manifest_ok = {"description": "Suíte com 3 agentes, 2 skills e 18 ferramentas nativas."}
    readme_ok = "3 agentes: orchestrator, coder, test-engineer. 2 skills: context-setup, smart-commit-worktrees. 18 ferramentas."

    ok_res = audit_plugin_catalog_sync(agents, skills, rules_ok, orch_ok, manifest_ok, readme_ok, tool_count=18)
    assert ok_res["ok"] is True
    assert ok_res["violations"] == []
    bad_tools = audit_plugin_catalog_sync(agents, skills, rules_ok, orch_ok, manifest_ok, readme_ok, tool_count=16)
    assert bad_tools["ok"] is False
    assert len(bad_tools["violations"]) == 3
    bad_res = audit_plugin_catalog_sync(
        agents, skills, "Agentes: orchestrator, coder. 16 MCP.", "Delegue apenas para coder.",
        {"description": "Suíte com 2 agentes, 1 skill e 16 ferramentas."},
        "Agents: orchestrator, coder. Skills: context-setup. 16 ferramentas.", tool_count=18,
    )
    assert bad_res["ok"] is False
    joined = " | ".join(bad_res["violations"])
    assert "test-engineer" in joined
    assert "smart-commit-worktrees" in joined
    assert "18" in joined
    assert len(bad_res["violations"]) >= 7
    assert format_session_start_hint("ok", presence_db_ok=True, venv_ready=True) == ""
    for kwargs, expected_token in (
        ({"mvi_status": "missing"}, "inicialize .agents/project.db via project_init / context-manager"),
        ({"mvi_status": "invalid"}, "repare .agents/context/"),
        ({"mvi_status": "ok", "presence_db_ok": False}, "presence_mesh.db"),
        ({"mvi_status": "ok", "venv_ready": False}, "bootstrap-venv"),
    ):
        hint = format_session_start_hint(**kwargs)
        assert hint != ""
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
    assert {"mvi", "venv", "tmp_expired", "presence_db", "severity", "ok"} <= set(no_mvi.keys())
    assert no_mvi["mvi"]["present"] is False and no_mvi["mvi"]["status"] == "missing"
    assert no_mvi["severity"] == "warning" and no_mvi["ok"] is True
    rc_no_mvi, cli_no_mvi = _run_cli_inproc(["doctor", "--workspace", str(tmp_path)], capsys)
    assert rc_no_mvi == 0 and dispatch_mcp_tool("workspace_doctor", {"workspace": str(tmp_path)}) == cli_no_mvi

    ctx_dir = tmp_path / ".agents" / "context"
    ctx_dir.mkdir(parents=True)
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "main.py").write_text("# Role: value\nX = 1\n", encoding="utf-8")
    (ctx_dir / "navigation.md").write_text(
        f"{VALID_HEADER}\n# Navigation\n- [Intel](project-intelligence.md)\n## Codebase References\n- `src/main.py`\n",
        encoding="utf-8",
    )
    (ctx_dir / "project-intelligence.md").write_text(f"{VALID_HEADER}\n# Project Intelligence\nDomínio.\n", encoding="utf-8")
    valid_res = workspace_doctor(str(tmp_path))
    assert valid_res["mvi"]["status"] == "ok" and valid_res["mvi"]["ok"] is True
    assert valid_res["severity"] == "healthy" and valid_res["ok"] is True
    assert dispatch_mcp_tool("workspace_doctor", {"workspace": str(tmp_path)}) == _run_cli_inproc(["doctor", "--workspace", str(tmp_path)], capsys)[1]

    monkeypatch.setattr(doctor_service, "get_suite_status", lambda: {"venv": {"ready": False}, "active_python": "", "version": "0"})
    bad_venv = workspace_doctor(str(tmp_path))
    assert bad_venv["venv"]["ok"] is False and bad_venv["severity"] == "error" and bad_venv["ok"] is False
    assert bad_venv["mvi"]["status"] == "ok"
    monkeypatch.setattr(doctor_service, "get_suite_status", healthy_venv)

    corrupt_db = tmp_path / "corrupt_presence.db"
    corrupt_db.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_HEADER_BYTES")
    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: corrupt_db)
    bad_db = workspace_doctor(str(tmp_path))
    assert bad_db["presence_db"]["exists"] is True and bad_db["presence_db"]["ok"] is False
    assert bad_db["severity"] == "error" and bad_db["ok"] is False and bad_db["mvi"]["status"] == "ok"
    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: missing_db)

    (ctx_dir / "navigation.md").write_text(
        f"{VALID_HEADER}\n# Navigation\n- [Broken](nao_existe.md)\n" + "\n".join(f"L{i}" for i in range(198)) + "\n",
        encoding="utf-8",
    )
    mcp_inv = dispatch_mcp_tool("workspace_doctor", {"workspace": str(tmp_path)})
    rc_inv, cli_inv = _run_cli_inproc(["doctor", "--workspace", str(tmp_path)], capsys)
    assert rc_inv == 1 and mcp_inv == cli_inv
    assert mcp_inv["mvi"]["status"] == "invalid" and mcp_inv["severity"] == "error" and mcp_inv["ok"] is False


def test_session_start_hook_mvi_hint_and_empty_workspace_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: tmp_path / "clean_presence.db")
    assert dispatch_hook_event("session-start", {"conversationId": "c-empty", "workspacePaths": []}) == {}
    missing_out = dispatch_hook_event("session-start", {"conversationId": "c1", "workspacePaths": [str(tmp_path)]})
    missing_msg = str(missing_out.get("systemMessage", ""))
    assert missing_out.get("decision") != "deny" and missing_msg != "" and "\n" not in missing_msg
    assert ".agents/project.db" in missing_msg and "context-manager" in missing_msg

    ctx_dir = tmp_path / ".agents" / "context"
    ctx_dir.mkdir(parents=True)
    (ctx_dir / "navigation.md").write_text("\n".join(f"Linha {i}" for i in range(200)) + "\n", encoding="utf-8")
    invalid_out = dispatch_hook_event("session-start", {"conversationId": "c2", "workspacePaths": [str(tmp_path)]})
    invalid_msg = str(invalid_out.get("systemMessage", ""))
    assert invalid_out.get("decision") != "deny" and invalid_msg != "" and "\n" not in invalid_msg
    assert "repare .agents/context/" in invalid_msg

    (ctx_dir / "navigation.md").write_text(f"{VALID_HEADER}\n# Navigation\n", encoding="utf-8")
    healthy_out = dispatch_hook_event("session-start", {"conversationId": "c3", "workspacePaths": [str(tmp_path)]})
    assert healthy_out.get("decision") != "deny"
    assert ".agents/context/" not in str(healthy_out.get("systemMessage", ""))


def test_clean_cut_project_db_passes_mvi_detector_stop_guard_and_doctor(fast_git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from suite.adapters.verification_store_adapter import VerificationStoreAdapter
    from suite.services.project_db_service import project_init
    from suite.services.session_lifecycle_service import evaluate_mvi_stop_guard

    monkeypatch.setattr(doctor_service, "get_suite_status", lambda: {"venv": {"ready": True}, "active_python": "py", "version": "1.0"})
    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: fast_git_repo / ".tmp" / "clean_presence.db")
    project_init(str(fast_git_repo), name="clean-cut", stack="python")
    assert not (fast_git_repo / ".agents" / "context").exists()
    assert session_adapter.has_mvi_context_dir(str(fast_git_repo)) is True
    assert doctor_service.build_session_start_workspace_hint([str(fast_git_repo)]) == ""
    doc = workspace_doctor(str(fast_git_repo))
    assert doc["mvi"]["status"] == "sqlite_first" and doc["mvi"]["ok"] is True and doc["severity"] == "healthy"
    VerificationStoreAdapter().mark_tree_dirty("cc-doc", str(fast_git_repo / "src" / "a.py"))
    VerificationStoreAdapter().mark_tree_verified("cc-doc", "pytest", "ok")
    assert evaluate_mvi_stop_guard({"conversationId": "cc-doc", "workspacePaths": [str(fast_git_repo)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}

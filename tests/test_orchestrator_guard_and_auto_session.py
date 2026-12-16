# Role: adapter
"""Testes TDD da Spec 0009: política pura MCP do orchestrator, adaptador SQLite WAL e propriedades."""

import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st
import pytest

from suite.adapters.session_runtime_state_adapter import (
    SessionRuntimeStateAdapter, detect_real_project_workspace, has_uncommitted_git_changes,
    is_valid_session_identifier, session_manifest_exists, to_workspace_relative_posix,
)
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.hook_response_policy import extract_injected_messages
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.policies.orchestrator_guard_policy import (
    ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS, detect_orchestrator_session, evaluate_orchestrator_mcp_access,
    extract_mcp_server_and_tool, format_commit_reminder, has_explicit_orchestrator_identity,
    is_suite_mcp_server, should_trigger_mvi_stop_guard,
)
from suite.policies.session_bundle_policy import apply_session_update, build_session_manifest
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.review_certification_service import get_tree_gate_status
from suite.services.session_lifecycle_service import (
    finalize_approved_stop_session, record_approved_pre_tool_activity, record_session_start_identity,
)


def _mcp_payload(conv_id: str, ws_l: list[str], server: str, tool: str, agent: str = "") -> dict[str, Any]:
    pl: dict[str, Any] = {
        "conversationId": conv_id,
        "workspacePaths": ws_l,
        "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": server, "ToolName": tool, "Arguments": {}}},
    }
    if agent:
        pl["agentName"] = agent
    return pl


def test_orchestrator_allowed_mcp_tools_matches_catalog_minus_verdict() -> None:
    all_catalog_tools = frozenset(str(item["name"]) for item in TOOLS_CATALOG)
    project_tools = frozenset(t for t in all_catalog_tools if t.startswith("project_"))
    assert len(all_catalog_tools) == 30 and len(project_tools) == 10
    assert "record_review_verdict" in all_catalog_tools
    assert ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS == all_catalog_tools - {"record_review_verdict"}
    assert len(ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS) == 29
    assert project_tools.issubset(ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS)
    assert "record_review_verdict" not in ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS


def test_is_suite_mcp_server_positive_negative_and_boundaries() -> None:
    for valid in ("agent-engineering-suite", "agent-engineering-suite_agent-engineering-suite", "AGENT-ENGINEERING-SUITE", "  Agent-Engineering-Suite_Agent-Engineering-Suite  "):
        assert is_suite_mcp_server(valid) is True
    for invalid in ("", "   ", "chrome-devtools", "sound-intelligence", "screen-readers-mcp", "agent-engineering-suite-evil", "other_agent-engineering-suite"):
        assert is_suite_mcp_server(invalid) is False


def test_detect_orchestrator_session_positive_negative_and_boundaries() -> None:
    bad_none: Any = None
    bad_str: Any = "orchestrator"
    non_dict: Any = "invalid"
    assert has_explicit_orchestrator_identity(bad_none) is False
    assert has_explicit_orchestrator_identity(bad_str) is False
    assert extract_mcp_server_and_tool("", {}) is None
    assert extract_mcp_server_and_tool("   ", {}) is None
    assert extract_mcp_server_and_tool("read_file", {}) is None
    assert extract_mcp_server_and_tool("call_mcp_tool", {"server_name": "chrome-devtools", "tool_name": "click"}) == ("chrome-devtools", "click")
    assert extract_mcp_server_and_tool("call_mcp_tool", {"serverName": "agent-engineering-suite", "toolName": "gate_status"}) == ("agent-engineering-suite", "gate_status")
    assert extract_mcp_server_and_tool("call_mcp_tool", {"server": "ext", "name": "ping"}) == ("ext", "ping")
    assert extract_mcp_server_and_tool("call_mcp_tool", non_dict) == ("", "")
    assert extract_mcp_server_and_tool("list_resources", {"ServerName": "screen-readers-mcp"}) == ("screen-readers-mcp", "list_resources")
    assert extract_mcp_server_and_tool("read_resource", {"serverName": "chrome-devtools", "Uri": "page://1"}) == ("chrome-devtools", "read_resource")
    assert extract_mcp_server_and_tool("mcp_agent-engineering-suite_agent-engineering-suite_gate_status", {}) == ("agent-engineering-suite_agent-engineering-suite", "gate_status")
    assert extract_mcp_server_and_tool("mcp_agent-engineering-suite_tasks_ready", {}) == ("agent-engineering-suite", "tasks_ready")
    assert extract_mcp_server_and_tool("mcp_solo", {}) == ("solo", "")
    assert extract_mcp_server_and_tool("mcp_chrome-devtools_click", {}) == ("chrome-devtools", "click")
    assert detect_orchestrator_session({}, "orchestrator", False, False) is True
    assert detect_orchestrator_session({}, "ORCHESTRATOR", False, True) is True
    assert detect_orchestrator_session({"agentName": "orchestrator"}, "main", False, False) is True
    assert detect_orchestrator_session({"agentRole": "Orchestrator"}, "main", False, False) is True
    assert detect_orchestrator_session({"agent": "ORCHESTRATOR"}, "main", False, False) is True
    assert detect_orchestrator_session({}, "main", True, False) is True
    assert detect_orchestrator_session({}, "main", False, False) is False
    assert detect_orchestrator_session({}, "main", True, True) is False
    assert detect_orchestrator_session({}, "main", False, True) is False
    for sub_role in ("coder", "test-engineer", "spec-reviewer", "security-reviewer", "nvgt-audiogame-specialist", ""):
        assert detect_orchestrator_session({}, sub_role, True, False) is False
        assert detect_orchestrator_session({"agentName": sub_role}, sub_role, True, False) is False


def test_evaluate_orchestrator_mcp_access_and_mvi_guard_exact_boundaries() -> None:
    assert evaluate_orchestrator_mcp_access(False, "chrome-devtools", "click") == {"decision": "allow"}
    assert evaluate_orchestrator_mcp_access(False, "agent-engineering-suite", "record_review_verdict") == {"decision": "allow"}

    for allowed_tool in sorted(ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS):
        assert evaluate_orchestrator_mcp_access(True, "agent-engineering-suite", allowed_tool) == {"decision": "allow"}
        assert evaluate_orchestrator_mcp_access(True, "agent-engineering-suite_agent-engineering-suite", allowed_tool.upper()) == {"decision": "allow"}

    verdict_res = evaluate_orchestrator_mcp_access(True, "agent-engineering-suite", "record_review_verdict")
    assert verdict_res["decision"] == "deny" and "record_review_verdict" in str(verdict_res.get("reason", ""))
    for denied_suite_tool in ("unknown_tool", "list_resources", "read_resource", ""):
        res = evaluate_orchestrator_mcp_access(True, "agent-engineering-suite", denied_suite_tool)
        assert res["decision"] == "deny" and str(res.get("reason", "")) != ""

    ext_res = evaluate_orchestrator_mcp_access(True, "chrome-devtools", "click")
    assert ext_res["decision"] == "deny"
    ext_reason = str(ext_res.get("reason", "")).lower()
    assert "chrome-devtools" in ext_reason and ("deleg" in ext_reason or "subagente" in ext_reason or "define_subagent" in ext_reason)

    assert should_trigger_mvi_stop_guard(True, False, False, True) is True
    for args in (
        (False, False, False, True), (True, True, False, True),
        (True, False, True, True), (True, False, False, False), (False, True, True, False),
    ):
        assert should_trigger_mvi_stop_guard(*args) is False
    assert format_commit_reminder(False) == ""
    reminder = format_commit_reminder(True)
    assert "smart-commit-worktrees" in reminder and "Conventional Commit" in reminder and "git push" in reminder


@settings(max_examples=20, deadline=None)
@given(
    is_orch=st.booleans(),
    server=st.sampled_from(["agent-engineering-suite", "agent-engineering-suite_agent-engineering-suite", "chrome-devtools", "sound-intelligence", ""]),
    tool=st.sampled_from(["workspace_doctor", "tasks_ready", "suite_status", "record_review_verdict", "list_resources", "read_resource", "click", ""]),
)
def test_property_orchestrator_mcp_access_invariants(is_orch: bool, server: str, tool: str) -> None:
    res = evaluate_orchestrator_mcp_access(is_orch, server, tool)
    expected_allow = (not is_orch) or (is_suite_mcp_server(server) and tool.strip().lower() in ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS)
    assert (res["decision"] == "allow") is expected_allow
    if not expected_allow:
        assert res["decision"] == "deny" and len(str(res.get("reason", "")).strip()) > 0


@settings(max_examples=20, deadline=None)
@given(is_git_repo=st.booleans(), has_mvi=st.booleans(), already_prompted=st.booleans(), has_code_edits=st.booleans())
def test_property_mvi_stop_guard_boolean_truth_table(
    is_git_repo: bool, has_mvi: bool, already_prompted: bool, has_code_edits: bool
) -> None:
    expected = is_git_repo and has_code_edits and (not has_mvi) and (not already_prompted)
    assert should_trigger_mvi_stop_guard(is_git_repo, has_mvi, already_prompted, has_code_edits) is expected


def test_integration_pre_tool_orchestrator_mcp_allowlist_and_inference(fast_git_repo: Path) -> None:
    ws_l = [str(fast_git_repo)]
    (fast_git_repo / ".agents" / "context").mkdir(parents=True)
    dispatch_hook_event("session-start", {"conversationId": "orch-mcp", "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Planejar"})
    for tname in ("workspace_doctor", "tasks_ready", "suite_status"):
        assert dispatch_hook_event("pre-tool", _mcp_payload("orch-mcp", ws_l, "agent-engineering-suite", tname, "orchestrator"))["decision"] == "allow"
    assert dispatch_hook_event("pre-tool", _mcp_payload("orch-mcp", ws_l, "agent-engineering-suite", "record_review_verdict", "orchestrator"))["decision"] == "deny"
    assert dispatch_hook_event("pre-tool", _mcp_payload("orch-mcp", ws_l, "sound-intelligence", "search_sounds", "orchestrator"))["decision"] == "deny"
    assert dispatch_hook_event("pre-tool", {"conversationId": "orch-mcp", "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": {"name": "mcp_chrome-devtools_click", "args": {"uid": "btn-1"}}})["decision"] == "deny"
    dispatch_hook_event("session-start", {"conversationId": "free-main", "workspacePaths": ws_l, "lastUserInput": "Inspecionar"})
    assert dispatch_hook_event("pre-tool", {"conversationId": "free-main", "workspacePaths": ws_l, "toolCall": {"name": "mcp_chrome-devtools_click", "args": {"uid": "btn-2"}}})["decision"] == "allow"
    dispatch_hook_event("session-start", {"conversationId": "inferred-orch", "workspacePaths": ws_l, "lastUserInput": "Orquestrar"})
    assert dispatch_hook_event("pre-tool", {"conversationId": "inferred-orch", "workspacePaths": ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "context-scout"}}})["decision"] == "allow"
    assert dispatch_hook_event("pre-tool", _mcp_payload("inferred-orch", ws_l, "chrome-devtools", "click"))["decision"] == "deny"


def test_integration_lazy_session_bundle_automation_and_clean_stop(fast_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import suite.services.session_lifecycle_service as sls
    monkeypatch.setattr(sls, "has_uncommitted_git_changes", lambda _ws: False)
    ws_l = [str(fast_git_repo)]
    (fast_git_repo / ".agents" / "context").mkdir(parents=True)
    sessions_dir = fast_git_repo / ".tmp" / "sessions"
    dispatch_hook_event("session-start", {"conversationId": "lazy-root-01", "workspacePaths": ws_l, "lastUserInput": "Só leitura"})
    assert not sessions_dir.exists()
    assert dispatch_hook_event("pre-tool", {"conversationId": "lazy-root-01", "workspacePaths": ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "context-scout"}}})["decision"] == "allow"
    manifest_path = sessions_dir / "lazy-root-01" / ".manifest.json"
    assert manifest_path.is_file()
    raw_active = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert raw_active["status"] == "active"
    assert raw_active["subagents"] == ["context-scout"]
    assert SessionRuntimeStateAdapter().get_flags("lazy-root-01")["session_manifest_initialized"] is True
    dispatch_hook_event("pre-invocation", {"conversationId": "lazy-root-01", "workspacePaths": ws_l, "invocationNum": 1})
    stop_pl = {"conversationId": "lazy-root-01", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
    assert dispatch_hook_event("stop", stop_pl) == {"decision": "allow"}
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["status"] == "completed"
    assert finalize_approved_stop_session(stop_pl, {"decision": "allow"}) == {"decision": "allow"}
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["status"] == "completed"
    loose = tmp_path / "loose_dir"
    loose.mkdir()
    assert detect_real_project_workspace([str(loose)]) == ("", False)
    record_approved_pre_tool_activity({"conversationId": "loose-01", "workspacePaths": [str(loose)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder"}}})
    assert not (loose / ".tmp").exists()


def test_session_runtime_state_adapter_and_helpers_direct(tmp_path: Path) -> None:
    adapter = SessionRuntimeStateAdapter()
    expected = {"explicit_orchestrator": False, "has_spawned_subagent": False, "has_direct_edit": False, "mvi_guard_prompted": False, "session_manifest_initialized": False}
    assert adapter.get_flags("fresh-state-01") == expected
    with closing(adapter.store.connect()) as conn:
        cols = [str(r["name"]) for r in conn.execute("PRAGMA table_info(session_runtime_flags)").fetchall()]
        assert str(conn.execute("PRAGMA integrity_check").fetchone()[0]).lower() == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert cols == ["root_session_id", "explicit_orchestrator", "has_spawned_subagent", "has_direct_edit", "mvi_guard_prompted", "session_manifest_initialized", "updated_at"]
    updated = adapter.update_flags("fresh-state-01", explicit_orchestrator=True, mvi_guard_prompted=True, session_manifest_initialized=True)
    assert updated["explicit_orchestrator"] is True and updated["mvi_guard_prompted"] is True and updated["session_manifest_initialized"] is True
    assert adapter.get_flags("fresh-state-01") == updated
    with pytest.raises(ValueError):
        adapter.update_flags("fresh-state-01", unknown_flag=True)
    record_session_start_identity({"conversationId": "direct-orch-id", "agentName": "orchestrator"})
    assert adapter.get_flags("direct-orch-id")["explicit_orchestrator"] is True
    proj = tmp_path / "py_proj"
    proj.mkdir()
    (proj / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    assert detect_real_project_workspace([str(proj)]) == (str(proj.resolve()), False)
    assert is_valid_session_identifier("valid_id-1") is True and is_valid_session_identifier("../evil") is False
    assert session_manifest_exists(str(proj), "../evil") is False
    assert to_workspace_relative_posix(str(proj), str(proj / "src" / "a.py")) == "src/a.py"
    assert to_workspace_relative_posix(str(proj), str(tmp_path / "outside.py")) == ""
    assert has_uncommitted_git_changes(str(proj), runner=lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=" M a.py\n")) is True
    assert has_uncommitted_git_changes(str(proj), runner=lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=" \n")) is False
    assert has_uncommitted_git_changes(str(proj), runner=lambda *_a, **_k: SimpleNamespace(returncode=1, stdout="err")) is False
    assert has_uncommitted_git_changes("", runner=lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=" M a.py")) is False
    base = build_session_manifest("sub-01", "Subagentes", "2026-12-03T10:00:00Z")
    u1 = apply_session_update(base, now_iso="2026-12-03T10:01:00Z", phase="delegating", subagents=["context-scout", " context-scout ", "", "coder"])
    assert base["subagents"] == [] and u1["subagents"] == ["context-scout", "coder"]


def test_integration_mvi_stop_guard_prompts_once_then_allows_without_loop(fast_git_repo: Path) -> None:
    ws, ws_l = str(fast_git_repo), [str(fast_git_repo)]
    assert not (fast_git_repo / ".agents" / "context").exists()
    (fast_git_repo / "tests").mkdir(exist_ok=True)
    test_file = fast_git_repo / "tests" / "test_sample_unit.py"
    code = "# Role: adapter\ndef test_ok() -> None:\n    assert 1 + 1 == 2\n"
    dispatch_hook_event("session-start", {"conversationId": "mvi-guard-01", "workspacePaths": ws_l, "lastUserInput": "Editar teste"})
    assert dispatch_hook_event("pre-tool", {"conversationId": "mvi-guard-01", "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(test_file), "Content": code}}})["decision"] == "allow"
    test_file.write_text(code, encoding="utf-8")
    status = get_tree_gate_status(ws, "mvi-guard-01")
    VerificationStoreAdapter().mark_tree_verified("mvi-guard-01", "pytest", status["files_digest"])
    stop_pl = {"conversationId": "mvi-guard-01", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
    first_stop = dispatch_hook_event("stop", stop_pl)
    assert first_stop["decision"] == "continue"
    reason = str(first_stop.get("reason", ""))
    assert ".agents/project.db" in reason and ("project_init" in reason or "context-setup" in reason) and "context-manager" not in reason
    second_stop = dispatch_hook_event("stop", stop_pl)
    assert second_stop == {"decision": "allow"}
    next_inv = dispatch_hook_event("pre-invocation", {"conversationId": "mvi-guard-01", "workspacePaths": ws_l})
    inv_msg = "\n".join(extract_injected_messages(next_inv))
    assert set(next_inv.keys()) == {"injectSteps"} and "smart-commit-worktrees" in inv_msg and "Conventional Commit" in inv_msg

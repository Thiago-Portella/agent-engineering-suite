# Role: adapter
"""Testes de integração 1-para-1 dos 5 cenários da Spec 0009 e dos bloqueios B1, B2 e B3."""

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.session_runtime_state_adapter import SessionRuntimeStateAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.hook_response_policy import extract_injected_messages
from suite.policies.orchestrator_guard_policy import ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.review_certification_service import get_tree_gate_status
import suite.services.session_lifecycle_service as sls


def _session_status(conv_id: str) -> str:
    with closing(PresenceStoreAdapter().connect()) as conn:
        row = conn.execute("SELECT status FROM agent_sessions WHERE conversation_id = ?", (conv_id,)).fetchone()
    return str(row["status"]) if row else ""


def _write_verified_test(repo: Path, conv_id: str, rel_name: str = "test_sample.py") -> Path:
    ws_l = [str(repo)]
    (repo / "tests").mkdir(exist_ok=True)
    target = repo / "tests" / rel_name
    code = "# Role: adapter\ndef test_ok() -> None:\n    assert 2 + 2 == 4\n"
    res = dispatch_hook_event(
        "pre-tool",
        {"conversationId": conv_id, "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(target), "Content": code}}},
    )
    assert res["decision"] == "allow"
    target.write_text(code, encoding="utf-8")
    digest = get_tree_gate_status(str(repo), conv_id)["files_digest"]
    VerificationStoreAdapter().mark_tree_verified(conv_id, "pytest", digest)
    return target


def test_scenario1_and_b2_lazy_session_denied_writes_post_tool_and_idempotent_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import suite.services.review_certification_service as rcs
    import suite.services.verification_service as vs

    repo = tmp_path / "repo_ws"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='s1'\n", encoding="utf-8")
    monkeypatch.setattr(sls, "has_uncommitted_git_changes", lambda _ws: False)
    git_mod_files: list[Path] = []
    monkeypatch.setattr(vs, "inspect_git_modified_code_files", lambda _r: list(git_mod_files))
    monkeypatch.setattr(rcs, "inspect_git_modified_code_files", lambda _r: list(git_mod_files))
    ws_l, sessions_dir, adapter = [str(repo)], repo / ".tmp" / "sessions", SessionRuntimeStateAdapter()
    (repo / ".agents" / "context").mkdir(parents=True)

    # SessionStart não cria .tmp/sessions/
    dispatch_hook_event("session-start", {"conversationId": "s1-root", "workspacePaths": ws_l, "lastUserInput": "Iniciar"})
    assert not sessions_dir.exists()

    # [B2] Negação por Gate U7/AST (sem # Role:) não cria .tmp/sessions/ e mantém has_direct_edit=False
    bad_prod = repo / "src" / "bad_mod.py"
    bad_prod.parent.mkdir(exist_ok=True)
    denied_u7 = dispatch_hook_event(
        "pre-tool",
        {"conversationId": "s1-root", "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(bad_prod), "Content": "x = 1\n"}}},
    )
    assert denied_u7["decision"] == "deny"
    assert not sessions_dir.exists()
    assert adapter.get_flags("s1-root")["has_direct_edit"] is False

    # [B2] Negação por sandbox read-only (spec-reviewer) também não cria .tmp/sessions/
    ro_proj = tmp_path / "ro_proj"
    ro_proj.mkdir()
    (ro_proj / "pyproject.toml").write_text("[project]\nname='ro'\n", encoding="utf-8")
    ro_ws = [str(ro_proj)]
    dispatch_hook_event("session-start", {"conversationId": "s1-ro", "workspacePaths": ro_ws, "lastUserInput": "Auditar"})
    with closing(PresenceStoreAdapter().connect()) as conn:
        conn.execute("UPDATE agent_sessions SET agent_role = 'spec-reviewer' WHERE conversation_id = 's1-ro'")
        conn.commit()
    denied_ro = dispatch_hook_event(
        "pre-tool",
        {"conversationId": "s1-ro", "workspacePaths": ro_ws, "toolCall": {"name": "write_file", "args": {"Path": str(ro_proj / "src" / "x.py"), "Content": "# Role: value\nx = 1\n"}}},
    )
    assert denied_ro["decision"] == "deny"
    assert not (ro_proj / ".tmp" / "sessions").exists()
    assert adapter.get_flags("s1-ro")["has_direct_edit"] is False

    # invoke_subagent 2x deduplica subagents e marca session_manifest_initialized=True
    for _ in range(2):
        assert dispatch_hook_event("pre-tool", {"conversationId": "s1-root", "workspacePaths": ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "context-scout"}}})["decision"] == "allow"
    manifest_path = sessions_dir / "s1-root" / ".manifest.json"
    assert manifest_path.is_file()
    m1 = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert m1["status"] == "active" and m1["subagents"] == ["context-scout"]
    assert adapter.get_flags("s1-root")["session_manifest_initialized"] is True

    # Edições repetidas + edição via PostToolUse(run_command) deduplicam files sem perder histórico
    t1 = _write_verified_test(repo, "s1-root", "test_one.py")
    _write_verified_test(repo, "s1-root", "test_one.py")
    assert dispatch_hook_event("pre-tool", {"conversationId": "s1-root", "workspacePaths": ws_l, "toolCall": {"name": "run_command", "args": {"CommandLine": "python -c pass"}}})["decision"] == "allow"
    t2 = repo / "tests" / "test_two.py"
    t2.write_text("# Role: adapter\ndef test_two() -> None:\n    assert True is not False\n", encoding="utf-8")
    git_mod_files.append(t2)
    dispatch_hook_event("post-tool", {"conversationId": "s1-root", "workspacePaths": ws_l, "toolCall": {"name": "run_command", "args": {"CommandLine": "python -c pass"}}})
    m2 = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert m2["subagents"] == ["context-scout"]
    assert m2["files"] == ["tests/test_one.py", "tests/test_two.py"]
    assert t1.is_file()

    # Stop fecha para completed e 2º Stop (ou sessão inexistente) é estritamente idempotente
    digest = get_tree_gate_status(str(repo), "s1-root")["files_digest"]
    VerificationStoreAdapter().mark_tree_verified("s1-root", "pytest", digest)
    dispatch_hook_event("pre-invocation", {"conversationId": "s1-root", "workspacePaths": ws_l, "invocationNum": 1})
    stop_pl = {"conversationId": "s1-root", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
    assert dispatch_hook_event("stop", stop_pl) == {"decision": "allow"}
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["status"] == "completed"
    assert dispatch_hook_event("stop", stop_pl) == {"decision": "allow"}
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["status"] == "completed"
    assert dispatch_hook_event("stop", {"conversationId": "never-created", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}
    assert not (sessions_dir / "never-created").exists()

    # Diretório avulso sem marcador de projeto não cria .tmp/sessions/
    loose = tmp_path / "loose_only"
    loose.mkdir()
    dispatch_hook_event("session-start", {"conversationId": "loose-s", "workspacePaths": [str(loose)], "lastUserInput": "Avulso"})
    assert dispatch_hook_event("pre-tool", {"conversationId": "loose-s", "workspacePaths": [str(loose)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder"}}})["decision"] == "allow"
    assert not (loose / ".tmp").exists()


def test_scenario2_and_b1_all_17_allowed_tools_and_resource_blocks(tmp_path: Path) -> None:
    ws_dir = tmp_path / "s2_ws"
    ws_dir.mkdir()
    ws_l = [str(ws_dir)]
    dispatch_hook_event("session-start", {"conversationId": "s2-orch", "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Governança"})

    assert len(ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS) == 29 and "project_query" in ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS
    for tname in sorted(ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS):
        res = dispatch_hook_event(
            "pre-tool",
            {"conversationId": "s2-orch", "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": tname, "Arguments": {}}}},
        )
        assert res["decision"] == "allow", f"Falhou para ferramenta permitida: {tname}"

    blocked_calls: list[dict[str, Any]] = [
        {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": "record_review_verdict"}},
        {"name": "call_mcp_tool", "args": {"serverName": "agent-engineering-suite", "toolName": "record_review_verdict"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "chrome-devtools", "ToolName": "navigate_page"}},
        {"name": "call_mcp_tool", "args": {"serverName": "sound-intelligence", "toolName": "search_sounds"}},
        {"name": "mcp_chrome-devtools_click", "args": {"uid": "b1"}},
        {"name": "list_resources", "args": {"ServerName": "screen-readers-mcp"}},
        {"name": "list_resources", "args": {"serverName": "agent-engineering-suite"}},
        {"name": "read_resource", "args": {"ServerName": "chrome-devtools", "Uri": "page://main"}},
        {"name": "read_resource", "args": {"serverName": "chrome-devtools", "uri": "page://camel"}},
    ]
    for tc in blocked_calls:
        res = dispatch_hook_event("pre-tool", {"conversationId": "s2-orch", "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": tc})
        assert res["decision"] == "deny", f"Deveria negar {tc}"
        assert "ORCHESTRATOR MCP GUARD" in str(res.get("reason", ""))


def test_scenario3_inferred_orchestrator_vs_free_main_and_hybrid_main(tmp_path: Path) -> None:
    repo = tmp_path / "s3_ws"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='s3'\n", encoding="utf-8")
    ws_l = [str(repo)]
    (repo / ".agents" / "context").mkdir(parents=True)

    # 1) main livre: MCP externo e list_resources liberados
    dispatch_hook_event("session-start", {"conversationId": "s3-free", "workspacePaths": ws_l, "lastUserInput": "Livre"})
    assert dispatch_hook_event("pre-tool", {"conversationId": "s3-free", "workspacePaths": ws_l, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "chrome-devtools", "ToolName": "click"}}})["decision"] == "allow"
    assert dispatch_hook_event("pre-tool", {"conversationId": "s3-free", "workspacePaths": ws_l, "toolCall": {"name": "list_resources", "args": {"ServerName": "chrome-devtools"}}})["decision"] == "allow"

    # 2) main inferido como orchestrator (chamou invoke_subagent, has_direct_edit=False): MCP externo bloqueado
    dispatch_hook_event("session-start", {"conversationId": "s3-inferred", "workspacePaths": ws_l, "lastUserInput": "Delegar"})
    assert dispatch_hook_event("pre-tool", {"conversationId": "s3-inferred", "workspacePaths": ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "context-scout"}}})["decision"] == "allow"
    assert dispatch_hook_event("pre-tool", {"conversationId": "s3-inferred", "workspacePaths": ws_l, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "chrome-devtools", "ToolName": "click"}}})["decision"] == "deny"

    # 3) main que delegou MAS também fez edição direta aprovada (has_direct_edit=True): MCP externo liberado
    hybrid_ws = tmp_path / "hybrid_proj"
    hybrid_ws.mkdir()
    (hybrid_ws / "pyproject.toml").write_text("[project]\nname='h'\n", encoding="utf-8")
    h_ws_l = [str(hybrid_ws)]
    dispatch_hook_event("session-start", {"conversationId": "s3-hybrid", "workspacePaths": h_ws_l, "lastUserInput": "Híbrido"})
    assert dispatch_hook_event("pre-tool", {"conversationId": "s3-hybrid", "workspacePaths": h_ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "context-scout"}}})["decision"] == "allow"
    _write_verified_test(hybrid_ws, "s3-hybrid", "test_hybrid.py")
    assert SessionRuntimeStateAdapter().get_flags("s3-hybrid")["has_direct_edit"] is True
    assert dispatch_hook_event("pre-tool", {"conversationId": "s3-hybrid", "workspacePaths": h_ws_l, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "chrome-devtools", "ToolName": "click"}}})["decision"] == "allow"


def test_scenario4_and_b3_mvi_guard_keeps_session_active_and_edge_cases(
    fast_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sls, "has_uncommitted_git_changes", lambda _ws: False)
    ws_l = [str(fast_git_repo)]
    dispatch_hook_event("session-start", {"conversationId": "s4-mvi", "workspacePaths": ws_l, "lastUserInput": "Editar"})
    _write_verified_test(fast_git_repo, "s4-mvi", "test_mvi.py")
    stop_pl = {"conversationId": "s4-mvi", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}

    # 1º Stop: continue + [B3] sessão continua ACTIVE no Presence Mesh
    first = dispatch_hook_event("stop", stop_pl)
    assert first["decision"] == "continue"
    assert ".agents/project.db" in str(first.get("reason", "")) and ("project_init" in str(first.get("reason", "")) or "context-setup" in str(first.get("reason", ""))) and "context-manager" not in str(first.get("reason", ""))
    assert _session_status("s4-mvi") == "ACTIVE"

    # 2º Stop: allow + sessão marcada IDLE sem loop infinito
    second = dispatch_hook_event("stop", stop_pl)
    assert second == {"decision": "allow"}
    assert _session_status("s4-mvi") == "IDLE"

    # Borda (c): repo Git sem edições de código -> allow na 1ª tentativa
    dispatch_hook_event("session-start", {"conversationId": "s4-noedit", "workspacePaths": ws_l, "lastUserInput": "Ler"})
    assert dispatch_hook_event("stop", {"conversationId": "s4-noedit", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}

    # Borda (a): .oac.json presente sem .agents/context/ -> allow na 1ª tentativa
    (fast_git_repo / ".oac.json").write_text("{}\n", encoding="utf-8")
    dispatch_hook_event("session-start", {"conversationId": "s4-oac", "workspacePaths": ws_l, "lastUserInput": "OAC"})
    _write_verified_test(fast_git_repo, "s4-oac", "test_oac.py")
    assert dispatch_hook_event("stop", {"conversationId": "s4-oac", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}

    # Borda (b): workspace não-Git (pyproject.toml) -> allow na 1ª tentativa
    non_git = tmp_path / "non_git_py"
    non_git.mkdir()
    (non_git / "pyproject.toml").write_text("[project]\nname='ng'\n", encoding="utf-8")
    dispatch_hook_event("session-start", {"conversationId": "s4-ng", "workspacePaths": [str(non_git)], "lastUserInput": "Py"})
    _write_verified_test(non_git, "s4-ng", "test_ng.py")
    assert dispatch_hook_event("stop", {"conversationId": "s4-ng", "workspacePaths": [str(non_git)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}


def test_scenario5_non_blocking_commit_reminder_dirty_vs_clean_and_no_edit(
    fast_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_l = [str(fast_git_repo)]
    (fast_git_repo / ".agents" / "context").mkdir(parents=True)

    # Dirty working tree com edição verificada -> allow limpo (sem systemMessage) + lembrete drenado no próximo PreInvocation
    dispatch_hook_event("session-start", {"conversationId": "s5-dirty", "workspacePaths": ws_l, "lastUserInput": "Commit"})
    _write_verified_test(fast_git_repo, "s5-dirty", "test_dirty.py")
    monkeypatch.setattr(sls, "has_uncommitted_git_changes", lambda _ws: True)
    res_dirty = dispatch_hook_event("stop", {"conversationId": "s5-dirty", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
    assert res_dirty == {"decision": "allow"}
    inv_dirty = dispatch_hook_event("pre-invocation", {"conversationId": "s5-dirty", "workspacePaths": ws_l})
    msg = "\n".join(extract_injected_messages(inv_dirty))
    assert set(inv_dirty.keys()) == {"injectSteps"}
    assert "smart-commit-worktrees" in msg and "Conventional Commit" in msg
    PresenceStoreAdapter().mark_session_status("s5-dirty", "IDLE", 0.0)

    # Working tree limpo com edição verificada -> allow limpo sem lembrete de commit
    dispatch_hook_event("session-start", {"conversationId": "s5-clean", "workspacePaths": ws_l, "lastUserInput": "Limpo"})
    _write_verified_test(fast_git_repo, "s5-clean", "test_clean.py")
    monkeypatch.setattr(sls, "has_uncommitted_git_changes", lambda _ws: False)
    res_clean = dispatch_hook_event("stop", {"conversationId": "s5-clean", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
    assert res_clean == {"decision": "allow"}
    inv_clean = dispatch_hook_event("pre-invocation", {"conversationId": "s5-clean", "workspacePaths": ws_l})
    assert "smart-commit-worktrees" not in "\n".join(extract_injected_messages(inv_clean))
    PresenceStoreAdapter().mark_session_status("s5-clean", "IDLE", 0.0)

    # Repo sujo mas sem edição de código na sessão -> allow limpo sem lembrete de commit
    dispatch_hook_event("session-start", {"conversationId": "s5-noedit", "workspacePaths": ws_l, "lastUserInput": "SemEdit"})
    monkeypatch.setattr(sls, "has_uncommitted_git_changes", lambda _ws: True)
    res_noedit = dispatch_hook_event("stop", {"conversationId": "s5-noedit", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
    assert res_noedit == {"decision": "allow"}
    inv_noedit = dispatch_hook_event("pre-invocation", {"conversationId": "s5-noedit", "workspacePaths": ws_l})
    assert "smart-commit-worktrees" not in "\n".join(extract_injected_messages(inv_noedit))

# Role: adapter
"""Regressões Rodada 4 (Spec 0039): SEC-H1, SEC-H2, SEC-M1, SEC-L1 e matadores de mutantes AST."""

from __future__ import annotations

import os, subprocess, time
from contextlib import closing
from pathlib import Path

import pytest

from suite.adapters.git_worktree_adapter import ensure_session_worktree, resolve_git_repo_root
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import canonicalize_fs_path, resolve_repo_root
from suite.policies.orchestrator_guard_policy import (
    evaluate_sub_orchestrator_recursion_guard, has_explicit_orchestrator_identity, is_spec_wave_workflow_call,
)
from suite.services.lifecycle_service import dispatch_hook_event

_FINISH_SUFFIX = "When you are done, call the finish tool with your result."


def _setup_ws(tmp_path: Path, name: str) -> tuple[Path, str]:
    ws = tmp_path / name
    (ws / "src").mkdir(parents=True)
    return ws, resolve_repo_root([str(ws)])[0]


def _insert_spawn(
    store: PresenceStoreAdapter, *, parent_id: str, root_session_id: str, agent_role: str, repo_root: str, spawned_at: float, slots: int = 1
) -> None:
    with closing(store.connect()) as conn:
        conn.execute(
            "INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES (?, ?, ?, ?, ?, ?)",
            (parent_id, root_session_id, agent_role, slots, repo_root, spawned_at),
        )
        conn.commit()


def _remaining_slots(store: PresenceStoreAdapter, parent_id: str, agent_role: str) -> int:
    with closing(store.connect()) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(remaining_slots), 0) FROM subagent_spawns WHERE parent_id = ? AND agent_role = ?;",
            (parent_id, agent_role),
        ).fetchone()
    return int(row[0]) if row is not None else 0


def test_sec_h1_empty_session_start_promotes_on_pre_invocation_and_enforces_guards(tmp_path: Path) -> None:
    """SEC-H1: SessionStart vazio sob topo único promove no PreInvocation (role='' e 'orchestrator') e ativa max_depth=1 + MCP guard."""
    ws, repo_root = _setup_ws(tmp_path, "ws_sec_h1")
    ws_l, store = [str(ws)], PresenceStoreAdapter()
    topo, sub1, sub2 = "topo-h1-single", "sub1-h1-empty", "sub2-h1-orch"

    dispatch_hook_event("session-start", {"conversationId": topo, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Coordenar"})
    assert dispatch_hook_event("pre-tool", {"conversationId": topo, "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": {"name": "run_workflow", "args": {"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py"}}}) == {"decision": "allow"}
    assert _remaining_slots(store, topo, "sub_orchestrator_wf") == 2

    # 1) sub1 e sub2 entram em paralelo com SessionStart vazio -> ambos caem em (topo, 'subagent', parent_root_id='').
    dispatch_hook_event("session-start", {"conversationId": sub1, "agentName": "", "workspacePaths": ws_l, "lastUserInput": ""})
    assert store.get_session_identity(sub1) == (topo, "subagent")
    assert store.get_parent_root_id(sub1) == ""
    dispatch_hook_event("session-start", {"conversationId": sub2, "agentName": "", "workspacePaths": ws_l, "lastUserInput": ""})
    assert store.get_session_identity(sub2) == (topo, "subagent")
    assert store.get_parent_root_id(sub2) == ""
    assert _remaining_slots(store, topo, "sub_orchestrator_wf") == 2

    # PreInvocation com _FINISH_SUFFIX e agentName="" promove sub1 para sub-árvore isolada e consome 1 slot.
    dispatch_hook_event("pre-invocation", {"conversationId": sub1, "agentName": "", "workspacePaths": ws_l, "lastUserInput": f"Spec 1\n{_FINISH_SUFFIX}"})
    assert store.get_session_identity(sub1) == (sub1, "orchestrator")
    assert store.get_parent_root_id(sub1) == topo
    assert _remaining_slots(store, topo, "sub_orchestrator_wf") == 1

    # Re-invocação não consome um 2º slot.
    dispatch_hook_event("pre-invocation", {"conversationId": sub1, "agentName": "", "workspacePaths": ws_l, "lastUserInput": f"Spec 1 cont\n{_FINISH_SUFFIX}"})
    assert _remaining_slots(store, topo, "sub_orchestrator_wf") == 1

    # Travas físicas ativas em sub1: max_depth=1 (spec_wave.py) e orchestrator_mcp_guard (MCP externo e record_review_verdict).
    deny_wf = dispatch_hook_event("pre-tool", {"conversationId": sub1, "agentName": "", "workspacePaths": ws_l, "toolCall": {"name": "run_workflow", "args": {"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py"}}})
    assert deny_wf["decision"] == "deny" and "max_depth=1" in deny_wf["reason"]
    deny_ext = dispatch_hook_event("pre-tool", {"conversationId": sub1, "agentName": "", "workspacePaths": ws_l, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "chrome-devtools", "ToolName": "click", "Arguments": {}}}})
    assert deny_ext["decision"] == "deny" and "ORCHESTRATOR MCP GUARD" in deny_ext["reason"]
    deny_rev = dispatch_hook_event("pre-tool", {"conversationId": sub1, "agentName": "", "workspacePaths": ws_l, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": "record_review_verdict", "Arguments": {}}}})
    assert deny_rev["decision"] == "deny" and "record_review_verdict" in deny_rev["reason"]
    assert dispatch_hook_event("pre-tool", {"conversationId": sub1, "agentName": "", "workspacePaths": ws_l, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": "gate_status", "Arguments": {}}}}) == {"decision": "allow"}

    # 2) Mesmo com pool genérico 'subagent' ativo, sub2 no PreInvocation com agentName="orchestrator" ainda promove!
    _insert_spawn(store, parent_id=topo, root_session_id=topo, agent_role="subagent", repo_root=repo_root, spawned_at=time.time() - 1.0, slots=2)
    dispatch_hook_event("pre-invocation", {"conversationId": sub2, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": f"Spec 2\n{_FINISH_SUFFIX}"})
    assert store.get_session_identity(sub2) == (sub2, "orchestrator")
    assert store.get_parent_root_id(sub2) == topo
    assert _remaining_slots(store, topo, "sub_orchestrator_wf") == 0


def test_sec_h1_guards_against_dag_wave_hijack_depth1_grandchild_and_non_wf_b2(tmp_path: Path) -> None:
    """SEC-H1 guardas negativos: protege dag_wave ('subagent'), coder tipado, netos de depth=1 e regra R2-B2."""
    ws, repo_root = _setup_ws(tmp_path, "ws_sec_h1_neg")
    store, now = PresenceStoreAdapter(), time.time()
    topo, sub1 = "topo-neg-h1", "sub1-neg-h1"

    store.upsert_session(topo, repo_root, repo_root, "m", "Coordenar", "ACTIVE", now - 20.0, explicit_role="orchestrator")
    store.register_sub_orchestrator_spawn(topo, sub1, workspace_path=str(ws / "wt1"), repo_root=repo_root, now_ts=now - 15.0)
    _insert_spawn(store, parent_id=topo, root_session_id=topo, agent_role="sub_orchestrator_wf", repo_root=repo_root, spawned_at=now - 10.0, slots=2)

    # (a) Pool 'subagent' de dag_wave.py ativo -> filho vazio + _FINISH_SUFFIX NÃO é promovido a orchestrator.
    assert store.upsert_session("dag-child", repo_root, repo_root, "m", "", "ACTIVE", now - 5.0) == topo
    _insert_spawn(store, parent_id=topo, root_session_id=topo, agent_role="subagent", repo_root=repo_root, spawned_at=now - 4.0, slots=2)
    assert store.upsert_session("dag-child", repo_root, repo_root, "m", f"Task\n{_FINISH_SUFFIX}", "ACTIVE", now - 3.0, explicit_role="", is_workflow_child=True) == topo
    assert store.get_session_identity("dag-child") == (topo, "subagent")
    assert store.get_parent_root_id("dag-child") == ""
    assert _remaining_slots(store, topo, "sub_orchestrator_wf") == 2

    with closing(store.connect()) as conn:
        conn.execute("DELETE FROM subagent_spawns WHERE agent_role = 'subagent';")
        conn.commit()

    # (b) Filho já tipado ('coder') ou recebendo role específico ('coder') não é promovido a orchestrator.
    assert store.upsert_session("typed-coder", repo_root, repo_root, "m", "", "ACTIVE", now - 2.5, explicit_role="coder") == topo
    assert store.upsert_session("typed-coder", repo_root, repo_root, "m", f"Code\n{_FINISH_SUFFIX}", "ACTIVE", now - 2.4, explicit_role="", is_workflow_child=True) == topo
    assert store.get_session_identity("typed-coder") == (topo, "coder")
    assert store.upsert_session("become-coder", repo_root, repo_root, "m", "", "ACTIVE", now - 2.3) == topo
    assert store.upsert_session("become-coder", repo_root, repo_root, "m", f"Code\n{_FINISH_SUFFIX}", "ACTIVE", now - 2.2, explicit_role="coder", is_workflow_child=True) == topo
    assert store.get_session_identity("become-coder") == (topo, "coder")

    # (c) Pai depth=1 nunca promove neto para depth=2 (mesmo com sub_orchestrator_wf de topo ou injetado em sub1).
    _insert_spawn(store, parent_id=sub1, root_session_id=sub1, agent_role="sub_orchestrator_wf", repo_root=repo_root, spawned_at=now - 2.0, slots=1)
    with closing(store.connect()) as conn:
        conn.execute(
            "INSERT INTO agent_sessions (conversation_id, root_session_id, parent_root_id, agent_role, repo_root, workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) "
            "VALUES (?, ?, '', 'subagent', ?, ?, 'm', '', 'ACTIVE', ?, ?)",
            ("gc-of-sub1", sub1, repo_root, repo_root, now - 1.9, now - 1.9),
        )
        conn.commit()
    assert store.upsert_session("gc-of-sub1", repo_root, repo_root, "m", f"GC\n{_FINISH_SUFFIX}", "ACTIVE", now - 1.8, explicit_role="orchestrator", is_workflow_child=True) == sub1
    assert store.get_parent_root_id("gc-of-sub1") == ""
    store.mark_session_status("gc-of-sub1", "STOPPED", now - 1.75)

    # (d) R2-B2: is_workflow_child=False + explicit_role="orchestrator" NUNCA consome sub_orchestrator_wf.
    assert store.upsert_session("non-wf-orch", repo_root, repo_root, "m", "", "ACTIVE", now - 1.7) == topo
    assert store.upsert_session("non-wf-orch", repo_root, repo_root, "m", "Humano", "ACTIVE", now - 1.6, explicit_role="orchestrator", is_workflow_child=False) == topo
    assert store.get_parent_root_id("non-wf-orch") == ""
    assert _remaining_slots(store, topo, "sub_orchestrator_wf") == 2

    # (e) Com apenas slot 'orchestrator': testa is_workflow_child=False/True x explicit_role=''/orchestrator e proteção a chat topo.
    with closing(store.connect()) as conn:
        conn.execute("DELETE FROM subagent_spawns;")
        conn.commit()
    assert store.upsert_session("direct-sub-race", repo_root, repo_root, "m", "", "ACTIVE", now - 1.5) == topo
    assert store.upsert_session("wf-empty-no-wf-slot", repo_root, repo_root, "m", "", "ACTIVE", now - 1.5) == topo
    assert store.upsert_session("wf-orch-uses-orch-slot", repo_root, repo_root, "m", "", "ACTIVE", now - 1.5) == topo
    assert store.upsert_session("top-human-stay", repo_root, repo_root, "m", "Chat topo", "ACTIVE", now - 1.5, explicit_role="main") == "top-human-stay"
    _insert_spawn(store, parent_id=topo, root_session_id=topo, agent_role="orchestrator", repo_root=repo_root, spawned_at=now - 1.0, slots=2)

    assert store.upsert_session("direct-sub-race", repo_root, repo_root, "m", "", "ACTIVE", now - 0.9, explicit_role="", is_workflow_child=False) == topo
    assert store.upsert_session("wf-empty-no-wf-slot", repo_root, repo_root, "m", f"W\n{_FINISH_SUFFIX}", "ACTIVE", now - 0.8, explicit_role="", is_workflow_child=True) == topo
    assert store.upsert_session("top-human-stay", repo_root, repo_root, "m", "Chat topo", "ACTIVE", now - 0.7, explicit_role="orchestrator", is_workflow_child=False) == "top-human-stay"
    assert store.get_parent_root_id("top-human-stay") == ""
    assert _remaining_slots(store, topo, "orchestrator") == 2

    assert store.upsert_session("direct-sub-race", repo_root, repo_root, "m", "", "ACTIVE", now - 0.6, explicit_role="orchestrator", is_workflow_child=False) == "direct-sub-race"
    assert store.get_parent_root_id("direct-sub-race") == topo
    assert store.upsert_session("wf-orch-uses-orch-slot", repo_root, repo_root, "m", f"W\n{_FINISH_SUFFIX}", "ACTIVE", now - 0.5, explicit_role="orchestrator", is_workflow_child=True) == "wf-orch-uses-orch-slot"
    assert store.get_parent_root_id("wf-orch-uses-orch-slot") == topo
    assert _remaining_slots(store, topo, "orchestrator") == 0


def test_sec_h2_atomic_register_sub_orchestrator_no_zombie_slot_idempotent_and_fail_closed(tmp_path: Path) -> None:
    """SEC-H2: resolve parent_root dentro de BEGIN IMMEDIATE, consome slot sem zumbi, mantém idempotência e bloqueia parent distinto/depth>1."""
    ws, repo_root = _setup_ws(tmp_path, "ws_sec_h2")
    store, now = PresenceStoreAdapter(), time.time()
    topo1, topo2, sub1 = "topo1-h2", "topo2-h2", "sub1-h2"

    store.upsert_session(topo1, repo_root, repo_root, "m", "Topo 1", "ACTIVE", now - 20.0, explicit_role="orchestrator")
    store.upsert_session(topo2, repo_root, repo_root, "m", "Topo 2", "ACTIVE", now - 19.0, explicit_role="orchestrator")
    store.upsert_session(sub1, repo_root, repo_root, "m", "", "ACTIVE", now - 10.0, explicit_role="main")
    assert store.get_parent_root_id(sub1) == ""
    _insert_spawn(store, parent_id=topo1, root_session_id=topo1, agent_role="orchestrator", repo_root=repo_root, spawned_at=now - 5.0, slots=1)

    res1 = store.register_sub_orchestrator_spawn(topo1, sub1, workspace_path=str(ws / "wt1"), repo_root=repo_root, now_ts=now)
    assert res1 == {"child_conversation_id": sub1, "root_session_id": sub1, "parent_root_id": topo1, "agent_role": "orchestrator", "updated_existing_session": True}
    assert store.get_session_identity(sub1) == (sub1, "orchestrator") and store.get_parent_root_id(sub1) == topo1
    assert _remaining_slots(store, topo1, "orchestrator") == 0

    _insert_spawn(store, parent_id=topo1, root_session_id=topo1, agent_role="orchestrator", repo_root=repo_root, spawned_at=now + 0.5, slots=1)
    res2 = store.register_sub_orchestrator_spawn(topo1, sub1, workspace_path=str(ws / "wt1"), repo_root=repo_root, now_ts=now + 1.0)
    assert res2["parent_root_id"] == topo1 and res2["updated_existing_session"] is True
    assert _remaining_slots(store, topo1, "orchestrator") == 1

    with pytest.raises(ValueError, match="parent_root_id"):
        store.register_sub_orchestrator_spawn(topo2, sub1, now_ts=now + 2.0)
    assert store.get_parent_root_id(sub1) == topo1

    with closing(store.connect()) as conn:
        conn.execute(
            "INSERT INTO subagent_direct_bindings (child_conversation_id, root_session_id, agent_role, bound_at) VALUES (?, ?, 'coder', ?)",
            ("gc-direct-only", sub1, now + 2.0),
        )
        conn.commit()
    with pytest.raises(ValueError, match="max_depth=1"):
        store.register_sub_orchestrator_spawn("gc-direct-only", "depth2-blocked", now_ts=now + 3.0)
    with pytest.raises(ValueError, match="si mesmo"):
        store.register_sub_orchestrator_spawn("gc-direct-only", sub1, now_ts=now + 3.0)

    res_new = store.register_sub_orchestrator_spawn(topo1, "sub-fresh-h2", repo_root=repo_root, now_ts=now + 4.0)
    assert res_new["updated_existing_session"] is False and _remaining_slots(store, topo1, "orchestrator") == 0
    with closing(store.connect()) as conn:
        assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_sec_m1_orchestrator_guard_policy_key_parity_and_nested_workflow_args() -> None:
    """SEC-M1: paridade de chaves em has_explicit_orchestrator_identity e is_spec_wave_workflow_call."""
    for key in ("agentName", "agentRole", "agent", "agent_role", "subagentType", "subagent_type", "typeName", "type_name"):
        assert has_explicit_orchestrator_identity({key: "orchestrator"}) is True
        assert has_explicit_orchestrator_identity({key: "  ORCHESTRATOR  "}) is True
        assert has_explicit_orchestrator_identity({key: "coder"}) is False
    assert has_explicit_orchestrator_identity({"other": "orchestrator"}) is False

    for nested_key in ("args", "arguments", "input", "tool_input", "Arguments", "Tool_Input"):
        blocked_dict = {"ScriptPath": "skills/parallel-execution/scripts/dag_wave.py", nested_key: {"tasks": [{"type_name": "orchestrator"}]}}
        blocked_json = {"ScriptPath": "dag_wave.py", nested_key: '{"tasks": [{"suggested_agent": "ORCHESTRATOR"}]}'}
        allowed_dict = {"ScriptPath": "dag_wave.py", nested_key: {"tasks": [{"type_name": "coder"}]}}
        assert is_spec_wave_workflow_call("run_workflow", blocked_dict) is True
        assert is_spec_wave_workflow_call("run_workflow", blocked_json) is True
        assert is_spec_wave_workflow_call("run_workflow", allowed_dict) is False
        ok_b, reason_b = evaluate_sub_orchestrator_recursion_guard("topo-m1", "run_workflow", blocked_dict)
        assert ok_b is False and "max_depth=1" in reason_b
        assert evaluate_sub_orchestrator_recursion_guard("topo-m1", "run_workflow", allowed_dict) == (True, "")


def test_sec_l1_resolve_git_repo_root_fallback_parity_on_secondary_worktree(
    fast_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEC-L1: resolve_git_repo_root no fallback (runner customizado e GIT_DIR) iguala o fast-path em worktree secundário."""
    pdata = Path(os.environ["PLUGIN_DATA"])
    wt_res = ensure_session_worktree(str(fast_git_repo), "spec-l1-wt", data_dir=pdata, branch_name="feat/spec-l1-wt")
    assert wt_res["ok"] is True
    wt_path = Path(wt_res["worktree_path"]).resolve()
    expected_main = canonicalize_fs_path(fast_git_repo)

    fast_root, fast_err = resolve_git_repo_root(str(wt_path), data_dir=pdata)
    assert fast_err == "" and fast_root == expected_main

    runner_root, runner_err = resolve_git_repo_root(
        str(wt_path), data_dir=pdata,
        runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout=f"{wt_path}\n", stderr=""),
    )
    assert runner_err == "" and runner_root == fast_root == expected_main

    wt_gitdir = (wt_path / ".git").read_text(encoding="utf-8").split(":", 1)[1].strip()
    monkeypatch.setenv("GIT_DIR", wt_gitdir)
    monkeypatch.setenv("GIT_WORK_TREE", str(wt_path))
    env_root, env_err = resolve_git_repo_root(str(wt_path), data_dir=pdata)
    assert env_err == "" and env_root == fast_root == expected_main

    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    main_runner_root, main_err = resolve_git_repo_root(
        str(fast_git_repo), data_dir=pdata,
        runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout=f"{fast_git_repo}\n", stderr=""),
    )
    assert main_err == "" and main_runner_root == str(fast_git_repo)

# Role: adapter
"""Testes TDD da Spec 0039 (c0039-03): PRESENCE v5 (parent_root_id), Sub-Orchestrator isolado e trava max_depth=1."""

from __future__ import annotations

import ast, asyncio, inspect, json, os, sqlite3, threading, time
from contextlib import closing
from pathlib import Path
from typing import Any

from hypothesis import given, settings, strategies as st
import pytest

from suite.adapters.antigravity_runtime_log_adapter import (
    resolve_child_role_from_parent_logs,
    resolve_post_tool_invoke_bindings_from_transcript,
)
from suite.adapters.gate_telemetry_adapter import read_gate_telemetry_summary
from suite.adapters.git_worktree_adapter import _compute_repo_hash
from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PRESENCE_SCHEMA_VERSION, PresenceStoreAdapter
from suite.adapters.repo_root_adapter import canonicalize_fs_path, resolve_repo_root
from suite.adapters.subagent_binding_adapter import SubagentBindingAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.antigravity_runtime_binding_policy import (
    is_bindable_specific_role, is_bindable_subagent_role,
    parse_parent_transcript_invoke_bindings, parse_workflow_task_log_for_child,
)
from suite.policies.gate_telemetry_policy import classify_gate_block
from suite.policies.hook_response_policy import extract_injected_messages
from suite.policies.orchestrator_guard_policy import evaluate_sub_orchestrator_recursion_guard, is_spec_wave_workflow_call
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.presence_service import PresenceCoordService
from suite.services.project_db_service import project_init
from suite.services.review_certification_service import get_tree_gate_status, submit_review_verdict
from suite.services.session_lifecycle_service import enforce_pre_tool_orchestrator_mcp_guard
from suite.services.verification_service import evaluate_stop_gate

_FINISH_SUFFIX = "When you are done, call the finish tool with your result."
_DAG_SCRIPT = Path(__file__).resolve().parent.parent / "skills" / "parallel-execution" / "scripts" / "dag_wave.py"


def _assert_sqlite_ok(conn: sqlite3.Connection) -> None:
    assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
    assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def _exec_dag_wave(args_dict: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    async def _fake_par(items: Any, fn: Any) -> list[Any]:
        return list(await asyncio.gather(*(fn(x) for x in items)))
    async def _fake_agent(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return {"status": "ok", "summary": "ok"}
    code = compile(_DAG_SCRIPT.read_text(encoding="utf-8"), str(_DAG_SCRIPT), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    ns: dict[str, Any] = {"__name__": "__wf__", "__file__": str(_DAG_SCRIPT), "agent": _fake_agent, "parallel": _fake_par, "phase": lambda _n: None, "log": lambda *_p: None, "args": args_dict, "WORKSPACES": ["/ws"]}
    coro = eval(code, ns)
    if inspect.iscoroutine(coro):
        asyncio.run(coro)
    return calls


@settings(max_examples=20, deadline=None, database=None)
@given(
    parent_root_id=st.sampled_from(["", "   ", "topo-root-1", "root-abc"]),
    tool_name=st.sampled_from(["invoke_subagent", "run_workflow", "swarm", "read_file", "edit_file"]),
    target=st.sampled_from(["orchestrator", "ORCHESTRATOR", "coder", "spec-reviewer", "skills/parallel-execution/scripts/spec_wave.py", "C:\\suite\\skills\\parallel-execution\\scripts\\SPEC_WAVE.PY", "skills/parallel-execution/scripts/dag_wave.py"]),
)
def test_c0039_03_property_recursion_guard_max_depth_invariants(parent_root_id: str, tool_name: str, target: str) -> None:
    """0039-c3 (propriedade): depth 0 sempre libera; depth 1 bloqueia orchestrator (invoke/swarm) e spec_wave.py."""
    args: dict[str, Any] = {"TypeName": target} if tool_name == "invoke_subagent" else ({"agents": [target]} if tool_name == "swarm" else {"ScriptPath": target})
    allowed, reason = evaluate_sub_orchestrator_recursion_guard(parent_root_id, tool_name, args)
    is_depth1 = bool(parent_root_id.strip())
    should_deny = is_depth1 and (
        (tool_name in {"invoke_subagent", "swarm"} and target.strip().lower() == "orchestrator")
        or (tool_name == "run_workflow" and target.replace("\\", "/").lower().rsplit("/", 1)[-1] == "spec_wave.py")
    )
    assert allowed is (not should_deny)
    assert ("max_depth=1" in reason) if should_deny else (reason == "")


def test_c0039_03_recursion_guard_and_runtime_binding_exact_boundaries() -> None:
    """0039-c3: fronteiras exatas de max_depth=1 (invoke/swarm/workflow/dag_wave), gate_telemetry e binding opt-in."""
    bad_none: Any = None
    assert evaluate_sub_orchestrator_recursion_guard("", "invoke_subagent", {"TypeName": "orchestrator"}) == (True, "")
    assert evaluate_sub_orchestrator_recursion_guard("   ", "run_workflow", {"ScriptPath": "spec_wave.py"}) == (True, "")
    assert evaluate_sub_orchestrator_recursion_guard(bad_none, "invoke_subagent", {"TypeName": "orchestrator"}) == (True, "")

    for role_key, role_val in (("TypeName", "orchestrator"), ("type_name", "  ORCHESTRATOR  "), ("subagent_type", "orchestrator"), ("agent_role", "orchestrator"), ("agent", "orchestrator"), ("subagent", "ORCHESTRATOR"), ("name", "Orchestrator")):
        ok, msg = evaluate_sub_orchestrator_recursion_guard("topo-1", "invoke_subagent", {role_key: role_val})
        assert ok is False and "max_depth=1" in msg

    assert evaluate_sub_orchestrator_recursion_guard("topo-1", "invoke_subagent", {"TypeName": "coder"}) == (True, "")
    assert evaluate_sub_orchestrator_recursion_guard("topo-1", "invoke_subagent", {"TypeName": 123}) == (True, "")
    assert evaluate_sub_orchestrator_recursion_guard("topo-1", "invoke_subagent", None) == (True, "")
    assert evaluate_sub_orchestrator_recursion_guard("topo-1", bad_none, None) == (True, "")
    assert evaluate_sub_orchestrator_recursion_guard("topo-1", "read_file", {"Path": "spec_wave.py"}) == (True, "")

    for blocked_swarm in (
        {"agents": ["coder", "orchestrator"]},
        {"agents": [{"type": "orchestrator", "prompt": "x"}]},
        {"tasks": [{"subagent": "ORCHESTRATOR"}]},
        {"config": '{"members": [{"role": "orchestrator"}]}'},
        {"agent": "orchestrator"},
    ):
        ok_sw, msg_sw = evaluate_sub_orchestrator_recursion_guard("topo-1", "swarm", blocked_swarm)
        assert ok_sw is False and "max_depth=1" in msg_sw, blocked_swarm
    for allowed_swarm in ({"agents": ["coder", "test-engineer"]}, {"agents": [{"type": "coder", "prompt": "Fix orchestrator"}]}, {}):
        assert evaluate_sub_orchestrator_recursion_guard("topo-1", "swarm", allowed_swarm) == (True, "")

    for blocked_wf in (
        {"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py"},
        {"script_path": "  C:\\repo\\skills\\parallel-execution\\scripts\\SPEC_WAVE.PY  "},
        {"ScriptPath": "spec_wave.py"},
        {"Script": "skills/parallel-execution/scripts/spec_wave.py"},
        {"script": "import spec_wave\n"},
        {"Script": 'await agent(type_name="orchestrator", prompt="exec")'},
        {"script": "await agent(TypeName = 'ORCHESTRATOR', prompt='exec')"},
        {"script": 'await agent(subagent_type="orchestrator", prompt="exec")'},
        {"Script": 'await agent("orchestrator", prompt="exec")'},
        {"Script": "await agent( 'ORCHESTRATOR' , prompt='x')"},
        {"Script": 'await agent(role="orchestrator", prompt="x")'},
        {"Script": 'await agent(name="ORCHESTRATOR", prompt="x")'},
        {"ScriptPath": "skills/parallel-execution/scripts/dag_wave.py", "Args": {"tasks": [{"suggested_agent": "orchestrator"}]}},
        {"script_path": "dag_wave.py", "args": {"tasks": [{"type_name": "ORCHESTRATOR"}]}},
        {"ScriptPath": "dag_wave.py", "Args": '{"tasks": [{"suggested_agent": "orchestrator"}]}'},
    ):
        assert is_spec_wave_workflow_call("run_workflow", blocked_wf) is True
        ok, msg = evaluate_sub_orchestrator_recursion_guard("topo-1", "run_workflow", blocked_wf)
        assert ok is False and "max_depth=1" in msg, blocked_wf

    for allowed_wf in (
        {"ScriptPath": "skills/parallel-execution/scripts/dag_wave.py"},
        {"ScriptPath": "skills/parallel-execution/scripts/dag_wave.py", "Args": {"tasks": [{"suggested_agent": "coder", "title": "Fix orchestrator"}]}},
        {"ScriptPath": "skills/closed-loop-engineering/scripts/blind_review_gate.py"},
        {"ScriptPath": "other_spec_wave.py"}, {"ScriptPath": 42}, {"Script": 123}, {"Script": None},
        {"Script": 'await agent(type_name="coder", prompt="t1")'},
        {"Script": 'await agent("coder", prompt="Fix orchestrator")'},
        {"Script": "# comentario sobre orchestrator sem spawn"}, {},
    ):
        assert is_spec_wave_workflow_call("run_workflow", allowed_wf) is False
        assert evaluate_sub_orchestrator_recursion_guard("topo-1", "run_workflow", allowed_wf) == (True, "")
    assert is_spec_wave_workflow_call("run_workflow", None) is False; assert is_spec_wave_workflow_call(bad_none, {"ScriptPath": "spec_wave.py"}) is False; assert is_spec_wave_workflow_call("invoke_subagent", {"ScriptPath": "spec_wave.py"}) is False
    d10: dict[str, Any] = {"TypeName": "orchestrator"}
    for i in range(10): d10 = {f"n{i}": d10}
    assert evaluate_sub_orchestrator_recursion_guard("topo-1", "swarm", d10)[0] is False; assert evaluate_sub_orchestrator_recursion_guard("topo-1", "swarm", {"extra": d10}) == (True, "")

    for bad_task in ({"subtask_id": "t1", "suggested_agent": "orchestrator", "target_files": ["a.py"]}, {"subtask_id": "t2", "type_name": " ORCHESTRATOR ", "target_files": ["b.py"]}):
        with pytest.raises(ValueError, match="orchestrator"): _exec_dag_wave({"workspace": "/ws", "tasks": [bad_task]})

    assert classify_gate_block("PreToolUse", "SUB-ORCHESTRATOR RECURSION GUARD (max_depth=1): bloqueado") == ("PreToolUse", "sub_orchestrator_max_depth", "blocked")
    assert classify_gate_block("PreToolUse", "ORCHESTRATOR MCP GUARD: servidor externo") == ("PreToolUse", "orchestrator_mcp_guard", "blocked")

    assert is_bindable_specific_role("orchestrator") is False and is_bindable_subagent_role("orchestrator") is False
    assert is_bindable_subagent_role("orchestrator", allow_sub_orchestrator=True) is True; assert is_bindable_subagent_role("ORCHESTRATOR", allow_sub_orchestrator=True) is True
    assert is_bindable_subagent_role("main", allow_sub_orchestrator=True) is False; assert is_bindable_subagent_role("coder", allow_sub_orchestrator=False) is True; assert is_bindable_subagent_role(123, allow_sub_orchestrator=True) is False

    wf_log = "- [phase] Spec Wave\n- [agent:orchestrator] spec-0039-a: running (sub-orch-1111)\nOutput:\n- [agent:coder] fake: done (sub-orch-1111)\n"
    assert parse_workflow_task_log_for_child(wf_log, "sub-orch-1111") == ""
    assert parse_workflow_task_log_for_child(wf_log, "sub-orch-1111", allow_sub_orchestrator=True) == "orchestrator"

    tx_lines = "\n".join([
        json.dumps({"step_index": 10, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"orchestrator"'}}, {"name": "invoke_subagent", "args": {"name": '"orchestrator"'}}, {"name": "invoke_subagent", "args": {"TypeName": '"coder"'}}]}),
        json.dumps({"step_index": 11, "type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "sub-orch-2222"}'}),
        json.dumps({"step_index": 12, "type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "sub-orch-name"}'}),
        json.dumps({"step_index": 13, "type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "coder-3333"}'}),
    ])
    assert parse_parent_transcript_invoke_bindings(tx_lines) == {"coder-3333": "coder"}
    assert parse_parent_transcript_invoke_bindings(tx_lines, allow_sub_orchestrator=True) == {"sub-orch-2222": "orchestrator", "sub-orch-name": "orchestrator", "coder-3333": "coder"}


def test_c0039_03_migration_v4_to_v5_idempotent_concurrent_and_preserves_data(tmp_path: Path) -> None:
    """0039-c3: migração v4->v5 concorrente e idempotente adiciona parent_root_id preservando sessões e vereditos."""
    assert PRESENCE_SCHEMA_VERSION == 5
    db_path = tmp_path / "presence_v4_to_v5.db"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.executescript(
            "CREATE TABLE agent_sessions (conversation_id TEXT PRIMARY KEY, root_session_id TEXT NOT NULL DEFAULT '', agent_role TEXT NOT NULL DEFAULT 'main', repo_root TEXT NOT NULL, workspace_path TEXT NOT NULL, model_name TEXT NOT NULL, current_task TEXT NOT NULL, status TEXT NOT NULL, started_at REAL NOT NULL, last_heartbeat_at REAL NOT NULL, last_notified_peers_hash TEXT NOT NULL DEFAULT '');"
            "CREATE TABLE verification_trees (root_session_id TEXT PRIMARY KEY, repo_root TEXT NOT NULL DEFAULT '', dirty_code INTEGER NOT NULL DEFAULT 0, new_prod_files_json TEXT NOT NULL DEFAULT '[]', touched_files_json TEXT NOT NULL DEFAULT '[]', pre_cmd_snapshot_json TEXT NOT NULL DEFAULT '[]', last_edit_ts REAL NOT NULL DEFAULT 0.0, last_verified_ts REAL NOT NULL DEFAULT 0.0, last_verified_cmd TEXT NOT NULL DEFAULT '', last_verified_digest TEXT NOT NULL DEFAULT '', async_wait_ts REAL NOT NULL DEFAULT 0.0, last_verified_mutants_survived INTEGER NOT NULL DEFAULT 0, active_spec_id TEXT NOT NULL DEFAULT '', last_verified_static_passed INTEGER NOT NULL DEFAULT 0, last_verified_smoke_passed INTEGER NOT NULL DEFAULT 0, last_verified_smoke_cmd TEXT NOT NULL DEFAULT '');"
            "CREATE TABLE review_verdicts (root_session_id TEXT NOT NULL, reviewer_role TEXT NOT NULL, reviewer_conv_id TEXT NOT NULL, verdict TEXT NOT NULL, files_digest TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', recorded_at REAL NOT NULL, PRIMARY KEY (root_session_id, reviewer_role));"
            "INSERT INTO agent_sessions VALUES ('v4-top', 'v4-top', 'orchestrator', '/repo', '/repo', 'm', 't', 'ACTIVE', 10.0, 20.0, '');"
            "INSERT INTO verification_trees (root_session_id, repo_root, active_spec_id, last_verified_digest) VALUES ('v4-top', '/repo', '0038-old', 'dig-v4');"
            "INSERT INTO review_verdicts VALUES ('v4-top', 'spec-reviewer', 'rev-v4', 'APPROVED', 'dig-v4', 'ok', 25.0);"
            "PRAGMA user_version = 4;"
        )
        conn.commit()
    barrier, errors = threading.Barrier(4), []
    def _worker() -> None:
        try:
            barrier.wait()
            PresenceStoreAdapter(db_path=db_path)
        except Exception as exc:
            errors.append(exc)
    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert errors == []
    store = PresenceStoreAdapter(db_path=db_path)
    store._ensure_schema()
    with closing(store.connect()) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 5
        _assert_sqlite_ok(conn)
        assert "parent_root_id" in {str(r["name"]) for r in conn.execute("PRAGMA table_info(agent_sessions);").fetchall()}
        sess = conn.execute("SELECT root_session_id, parent_root_id, agent_role FROM agent_sessions WHERE conversation_id = 'v4-top';").fetchone()
        vt = conn.execute("SELECT active_spec_id, last_verified_digest FROM verification_trees WHERE root_session_id = 'v4-top';").fetchone()
        rv = conn.execute("SELECT verdict, files_digest FROM review_verdicts WHERE root_session_id = 'v4-top' AND reviewer_role = 'spec-reviewer';").fetchone()
    assert tuple(sess) == ("v4-top", "", "orchestrator") and tuple(vt) == ("0038-old", "dig-v4") and tuple(rv) == ("APPROVED", "dig-v4")
    assert store.get_parent_root_id("v4-top") == "" and store.get_parent_root_id("inexistente") == "" and store.get_parent_root_id("") == ""


def test_c0039_03_parallel_sub_orchestrators_isolated_trees_grandchildren_and_stop_gate(tmp_path: Path) -> None:
    """0039-c3: 2 Sub-Orchestrators paralelos têm sub-árvores isoladas (dirty, spec, verify, verdicts, netos, depth<=1 e Stop gate)."""
    ws_main, wt1, wt2 = tmp_path / "repo_main", tmp_path / "wt_spec_a", tmp_path / "wt_spec_b"
    for d in (ws_main, wt1, wt2):
        (d / "src").mkdir(parents=True)
    file_a, file_b = wt1 / "src" / "mod_a.py", wt2 / "src" / "mod_b.py"
    file_a.write_text("# Role: policy\nVAL_A = 1\n", encoding="utf-8")
    file_b.write_text("# Role: policy\nVAL_B = 2\n", encoding="utf-8")

    store, vstore = PresenceStoreAdapter(), VerificationStoreAdapter()
    graph, binder = PresenceGraphAdapter(store), SubagentBindingAdapter(store)
    repo_root, now = str(ws_main.resolve()), time.time()
    topo_id, sub1_id, sub2_id = "topo-root-39", "sub-orch-39-a", "sub-orch-39-b"
    store.upsert_session(topo_id, repo_root, repo_root, "m", "Orquestrar 2 specs", "ACTIVE", now, explicit_role="orchestrator")

    for bad_pair in (("", sub1_id), (topo_id, ""), (topo_id, topo_id)):
        with pytest.raises(ValueError):
            store.register_sub_orchestrator_spawn(*bad_pair)

    graph.record_subagent_spawn(topo_id, repo_root, now + 1.0, agent_role="orchestrator", child_conv_id=sub1_id, workspace_path=str(wt1.resolve()))
    rebind = binder.bind_child_session(sub1_id, topo_id, "orchestrator", now + 1.5)
    assert rebind["updated_existing_session"] is True and rebind["root_session_id"] == sub1_id
    bind_res = binder.bind_child_session(sub2_id, topo_id, "orchestrator", now + 2.0)
    assert bind_res["root_session_id"] == sub2_id and bind_res["parent_root_id"] == topo_id and bind_res["agent_role"] == "orchestrator"
    store.upsert_session(sub2_id, repo_root, str(wt2.resolve()), "m", "Spec B", "ACTIVE", now + 2.5, explicit_role="orchestrator")

    # Fail-closed max_depth=1 em register_sub_orchestrator_spawn (depth > 1 e promoção de pai já com filhos)
    with pytest.raises(ValueError, match="max_depth=1"):
        store.register_sub_orchestrator_spawn(sub1_id, "sub-depth-2")
    with pytest.raises(ValueError, match="max_depth=1"):
        store.register_sub_orchestrator_spawn("super-topo", topo_id)

    assert store.get_session_identity(topo_id) == (topo_id, "orchestrator") and store.get_parent_root_id(topo_id) == ""
    assert store.get_session_identity(sub1_id) == (sub1_id, "orchestrator") and store.get_parent_root_id(sub1_id) == topo_id
    assert store.get_session_identity(sub2_id) == (sub2_id, "orchestrator") and store.get_parent_root_id(sub2_id) == topo_id

    vstore.set_active_spec(sub1_id, "0039-spec-a")
    vstore.set_active_spec(sub2_id, "0039-spec-b")
    assert vstore.get_tree_state(topo_id)["active_spec_id"] == "" and vstore.get_tree_state(sub1_id)["active_spec_id"] == "0039-spec-a" and vstore.get_tree_state(sub2_id)["active_spec_id"] == "0039-spec-b"
    children = graph.list_child_sub_orchestrators(topo_id)
    assert graph.list_child_sub_orchestrators("") == []
    assert [c["conversation_id"] for c in children] == [sub1_id, sub2_id] and [c["active_spec_id"] for c in children] == ["0039-spec-a", "0039-spec-b"]
    assert children[0]["workspace_path"] == str(wt1.resolve()) and children[1]["workspace_path"] == str(wt2.resolve()) and children[1]["current_task"] == "Spec B"

    coder1, spec_rev1, sec_rev1, coder2 = "coder-sub1", "spec-rev-sub1", "sec-rev-sub1", "coder-sub2"
    graph.record_subagent_spawn(sub1_id, repo_root, now + 3.0, agent_role="coder", slots=1)
    assert store.upsert_session(coder1, repo_root, str(wt1.resolve()), "m", "", "ACTIVE", now + 3.1, explicit_role="coder") == sub1_id
    binder.bind_child_session(spec_rev1, sub1_id, "spec-reviewer", now + 3.2)
    binder.bind_child_session(sec_rev1, sub1_id, "security-reviewer", now + 3.3)
    graph.record_subagent_spawn(sub2_id, repo_root, now + 3.4, agent_role="coder", slots=1)
    assert store.upsert_session(coder2, repo_root, str(wt2.resolve()), "m", "", "ACTIVE", now + 3.5, explicit_role="coder") == sub2_id
    with pytest.raises(ValueError, match="max_depth=1"):
        store.register_sub_orchestrator_spawn(coder1, "sub-depth-2-gc")
    assert store.get_session_identity(coder1) == (sub1_id, "coder") and store.get_session_identity(spec_rev1) == (sub1_id, "spec-reviewer") and store.get_session_identity(sec_rev1) == (sub1_id, "security-reviewer") and store.get_session_identity(coder2) == (sub2_id, "coder")

    vstore.mark_tree_dirty(coder1, str(file_a), is_new_file=True, repo_root=str(wt1.resolve()))
    assert vstore.get_tree_state(sub1_id)["dirty_code"] is True and vstore.get_tree_state(sub2_id)["dirty_code"] is False and vstore.get_tree_state(topo_id)["dirty_code"] is False
    assert evaluate_stop_gate({"conversationId": coder1, "workspacePaths": [str(wt1)], "terminationReason": "NO_TOOL_CALL"}, store=store) == {"decision": "allow"}
    stop_sub1_dirty = evaluate_stop_gate({"conversationId": sub1_id, "workspacePaths": [str(wt1)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert stop_sub1_dirty["decision"] == "continue" and "STOP GATE" in stop_sub1_dirty["reason"]

    vstore.mark_tree_dirty(coder2, str(file_b), is_new_file=True, repo_root=str(wt2.resolve()))
    _, dig_a = vstore.compute_candidate_entries_and_digest([str(file_a)], workspace=str(wt1))
    vstore.mark_tree_verified(sub1_id, "pytest -q", dig_a, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    assert get_tree_gate_status(str(wt1), conv_id=sub1_id)["verify_receipt"]["valid"] is True and vstore.get_tree_state(sub2_id)["dirty_code"] is True
    spec_ev = {"reachability": ["src/mod_a.py verificado"], "orphans_checked": True, "vision_alignment": "Alinhado a 0039-c3", "e2e_evidence": "sub1 validado em disco"}
    assert submit_review_verdict(str(wt1), spec_rev1, "spec-reviewer", "APPROVED", "ok a", evidence=spec_ev)["ok"] is True
    assert submit_review_verdict(str(wt1), sec_rev1, "security-reviewer", "APPROVED", "ok sec a")["ok"] is True
    assert get_tree_gate_status(str(wt1), conv_id=sub1_id)["pending_reviews"] == [] and vstore.get_tree_state(sub2_id)["verdicts"] == {}
    assert evaluate_stop_gate({"conversationId": sub1_id, "workspacePaths": [str(wt1)], "terminationReason": "NO_TOOL_CALL"}, store=store) == {"decision": "allow"}
    stop_sub2 = evaluate_stop_gate({"conversationId": sub2_id, "workspacePaths": [str(wt2)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert stop_sub2["decision"] == "continue" and "STOP GATE" in stop_sub2["reason"]


def test_c0039_03_e2e_hooks_max_depth_mcp_guard_spec_wave_and_hierarchy_peers(tmp_path: Path) -> None:
    """0039-c3 E2E hooks: max_depth=1, gate_telemetry 1-hit, orchestrator_mcp_guard, PostToolUse e peers."""
    ws = tmp_path / "ws_e2e"
    wt1, wt2 = ws / ".worktrees" / "feat-a", ws / ".worktrees" / "feat-b"
    for d in (ws, wt1, wt2):
        (d / "src").mkdir(parents=True)
    assert project_init(str(ws), name="spec39-e2e")["ok"] is True

    store = PresenceStoreAdapter()
    graph = PresenceGraphAdapter(store)
    topo_id, sub1_id, sub2_id, sub3_post_id, indep_id = "topo-e2e-39", "sub-e2e-39-1", "sub-e2e-39-2", "sub-e2e-39-3", "indep-top-39"

    dispatch_hook_event("session-start", {"conversationId": topo_id, "agentName": "orchestrator", "workspacePaths": [str(ws)], "lastUserInput": "Onda de specs"})
    assert dispatch_hook_event("pre-tool", {"conversationId": topo_id, "agentName": "orchestrator", "workspacePaths": [str(ws)], "toolCall": {"name": "run_workflow", "args": {"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py", "Args": {"max_parallel_specs": 3}}}}) == {"decision": "allow"}
    assert dispatch_hook_event("pre-tool", {"conversationId": topo_id, "agentName": "orchestrator", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "orchestrator"}}}) == {"decision": "allow"}

    repo_root, _ = resolve_repo_root([str(ws)])
    now = time.time()
    assert store.upsert_session(sub1_id, repo_root, str(wt1.resolve()), "m", f"Spec A\n{_FINISH_SUFFIX}", "ACTIVE", now, explicit_role="orchestrator", is_workflow_child=True) == sub1_id
    assert store.upsert_session(sub2_id, repo_root, str(wt2.resolve()), "m", f"Spec B\n{_FINISH_SUFFIX}", "ACTIVE", now + 0.1, explicit_role="", is_workflow_child=True) == sub2_id
    assert store.get_session_identity(sub1_id) == (sub1_id, "orchestrator") and store.get_parent_root_id(sub1_id) == topo_id
    assert store.get_session_identity(sub2_id) == (sub2_id, "orchestrator") and store.get_parent_root_id(sub2_id) == topo_id
    assert graph.list_active_peers(topo_id, repo_root, now + 0.2) == [] and graph.list_active_peers(sub1_id, repo_root, now + 0.2) == [] and graph.list_active_peers(sub2_id, repo_root, now + 0.2) == []

    cols_sql = "(conversation_id, root_session_id, agent_role, repo_root, workspace_path, model_name, current_task, status, started_at, last_heartbeat_at, last_notified_peers_hash, parent_root_id)"
    wt3_str = str((ws / ".worktrees" / "feat-c").resolve())
    with closing(store.connect()) as conn:
        conn.execute(f"INSERT INTO agent_sessions {cols_sql} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", ("sub-no-ws", "sub-no-ws", "orchestrator", repo_root, "", "m", "", "ACTIVE", now, now + 0.2, "", topo_id))
        conn.execute(f"INSERT INTO agent_sessions {cols_sql} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", ("gc-has-ws", "sub-no-ws", "coder", repo_root, wt3_str, "m", "", "ACTIVE", now + 0.01, now + 0.2, "", ""))
        conn.commit()
    assert graph.list_active_peers("gc-has-ws", repo_root, now + 0.25) == []
    store.mark_session_status("sub-no-ws", "STOPPED", now + 0.25)
    store.mark_session_status("gc-has-ws", "STOPPED", now + 0.25)
    with closing(store.connect()) as conn:
        conn.execute(f"INSERT INTO agent_sessions {cols_sql} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", ("pm-1", "peer-multi", "coder", repo_root, str(wt2.resolve()), "m", "", "ACTIVE", now + 0.02, now + 0.2, "", ""))
        conn.execute(f"INSERT INTO agent_sessions {cols_sql} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", ("pm-2", "peer-multi", "coder", repo_root, str(wt2.resolve()), "m", "", "ACTIVE", now + 0.03, now + 0.2, "", topo_id))
        conn.execute(f"INSERT INTO agent_sessions {cols_sql} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", ("p-inh-c", "peer-inh", "coder", repo_root, str(wt2.resolve()), "m", "", "ACTIVE", now + 0.01, now + 0.2, "", topo_id))
        conn.execute(f"INSERT INTO agent_sessions {cols_sql} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", ("peer-inh", "peer-inh", "orchestrator", repo_root, repo_root, "m", "", "ACTIVE", now + 0.02, now + 0.2, "", topo_id))
        conn.commit()
    assert graph.list_active_peers(sub1_id, repo_root, now + 0.25) == []
    assert next(p for p in graph.list_active_peers("", repo_root, now + 0.25) if p["conversation_id"] == "peer-inh")["workspace_path"] == str(wt2.resolve())
    for _sid in ("pm-1", "pm-2", "p-inh-c", "peer-inh"): store.mark_session_status(_sid, "STOPPED", now + 0.26)

    sub_same_wt = "sub-e2e-same-wt1"
    store.register_sub_orchestrator_spawn(topo_id, sub_same_wt, workspace_path=str(wt1.resolve()), repo_root=repo_root, now_ts=now + 0.2)
    assert any(p["conversation_id"] == sub_same_wt for p in graph.list_active_peers(sub1_id, repo_root, now + 0.3))
    store.mark_session_status(sub_same_wt, "STOPPED", now + 0.3)

    late_sub = "sub-e2e-late-wf"
    assert store.upsert_session(late_sub, repo_root, str(wt2.resolve()), "m", "Inicial", "ACTIVE", now + 0.3, is_workflow_child=False) == late_sub
    assert store.upsert_session(late_sub, repo_root, str(wt2.resolve()), "m", "Inicial", "ACTIVE", now + 0.4, is_workflow_child=True) == late_sub
    assert store.get_session_identity(late_sub) == (late_sub, "orchestrator") and store.get_parent_root_id(late_sub) == topo_id
    store.mark_session_status(late_sub, "STOPPED", now + 0.4)

    graph.record_subagent_spawn(topo_id, repo_root, now + 0.5, agent_role="orchestrator", slots=1)
    assert store.upsert_session("sub-no-role", repo_root, str(wt2.resolve()), "m", "", "ACTIVE", now + 0.6) == "sub-no-role"
    assert store.get_session_identity("sub-no-role") == ("sub-no-role", "orchestrator") and store.get_parent_root_id("sub-no-role") == topo_id
    store.mark_session_status("sub-no-role", "STOPPED", now + 0.6)

    indep_start = dispatch_hook_event("session-start", {"conversationId": indep_id, "workspacePaths": [str(ws)], "lastUserInput": "Chat paralelo humano"})
    assert store.get_parent_root_id(indep_id) == "" and "[PRESENCE-MESH]" in "\n".join(extract_injected_messages(indep_start))
    assert any(p["conversation_id"] == topo_id for p in graph.list_active_peers(indep_id, repo_root, time.time()))

    # 3) Trava física PreToolUse max_depth=1 + telemetria sem dupla contagem (0 hits em orchestrator_mcp_guard!)
    deny_orch = dispatch_hook_event("pre-tool", {"conversationId": sub1_id, "agentName": "orchestrator", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "orchestrator"}}})
    deny_wave = dispatch_hook_event("pre-tool", {"conversationId": sub1_id, "agentName": "orchestrator", "workspacePaths": [str(ws)], "toolCall": {"name": "run_workflow", "args": {"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py"}}})
    deny_swarm = dispatch_hook_event("pre-tool", {"conversationId": sub1_id, "agentName": "orchestrator", "workspacePaths": [str(ws)], "toolCall": {"name": "swarm", "args": {"agents": ["orchestrator"]}}})
    deny_inline = enforce_pre_tool_orchestrator_mcp_guard({"conversationId": sub1_id, "agentName": "orchestrator", "workspacePaths": [str(ws)], "toolCall": {"name": "run_workflow", "args": {"Script": 'await agent(type_name="orchestrator")'}}}, store=store)
    assert deny_orch["decision"] == "deny" and "max_depth=1" in deny_orch["reason"]
    assert deny_wave["decision"] == "deny" and "max_depth=1" in deny_wave["reason"]
    assert deny_swarm["decision"] == "deny" and "max_depth=1" in deny_swarm["reason"]
    assert deny_inline["decision"] == "deny" and "max_depth=1" in deny_inline["reason"]

    with closing(store.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM subagent_spawns WHERE parent_id = ?;", (sub1_id,)).fetchone()[0] == 0
    tele_ws = read_gate_telemetry_summary(ws)
    assert tele_ws["total_blocks"] == 3
    assert tele_ws["top_rules"] == [{"gate_stage": "PreToolUse", "rule_code": "sub_orchestrator_max_depth", "outcome": "blocked", "hit_count": 3}]

    assert dispatch_hook_event("pre-tool", {"conversationId": sub1_id, "agentName": "orchestrator", "workspacePaths": [str(wt1)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder"}}}) == {"decision": "allow"}
    assert dispatch_hook_event("pre-tool", {"conversationId": sub1_id, "agentName": "orchestrator", "workspacePaths": [str(wt1)], "toolCall": {"name": "run_workflow", "args": {"ScriptPath": "skills/parallel-execution/scripts/dag_wave.py"}}}) == {"decision": "allow"}
    grandchild_id = "gc-coder-sub1"
    SubagentBindingAdapter(store).bind_child_session(grandchild_id, sub1_id, "coder", time.time())
    gc_payload = {"conversationId": grandchild_id, "workspacePaths": [str(wt1)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "orchestrator"}}}
    assert dispatch_hook_event("pre-tool", gc_payload)["decision"] == "deny"
    assert enforce_pre_tool_orchestrator_mcp_guard(gc_payload, store=store)["decision"] == "deny"

    # Telemetria exata: chamadas diretas de serviço não duplicam; dispatch_hook_event grava exatamente 1 hit em sub_orchestrator_max_depth
    ws_ps_tele = tmp_path / "ws_ps_tele"
    ws_ps_tele.mkdir()
    assert project_init(str(ws_ps_tele), name="ps-tele")["ok"] is True
    gc_tele_pl = {"conversationId": grandchild_id, "workspacePaths": [str(ws_ps_tele)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "orchestrator"}}}
    assert PresenceCoordService(store=store).on_pre_tool_use(gc_tele_pl)["decision"] == "deny"
    assert enforce_pre_tool_orchestrator_mcp_guard(gc_tele_pl, store=store)["decision"] == "deny"
    assert read_gate_telemetry_summary(ws_ps_tele)["total_blocks"] == 0
    assert dispatch_hook_event("pre-tool", gc_tele_pl)["decision"] == "deny"
    t1 = read_gate_telemetry_summary(ws_ps_tele)
    assert t1["total_blocks"] == 1 and t1["top_rules"] == [{"gate_stage": "PreToolUse", "rule_code": "sub_orchestrator_max_depth", "outcome": "blocked", "hit_count": 1}]

    # 4) orchestrator_mcp_guard segue ativo em sub1
    deny_verdict = dispatch_hook_event("pre-tool", {"conversationId": sub1_id, "agentName": "orchestrator", "workspacePaths": [str(wt1)], "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": "record_review_verdict", "Arguments": {}}}})
    deny_ext = dispatch_hook_event("pre-tool", {"conversationId": sub1_id, "agentName": "orchestrator", "workspacePaths": [str(wt1)], "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "chrome-devtools", "ToolName": "click", "Arguments": {}}}})
    assert deny_verdict["decision"] == "deny" and "record_review_verdict" in deny_verdict["reason"]
    assert deny_ext["decision"] == "deny" and "chrome-devtools" in deny_ext["reason"]
    assert dispatch_hook_event("pre-tool", {"conversationId": sub1_id, "agentName": "orchestrator", "workspacePaths": [str(wt1)], "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": "gate_status", "Arguments": {}}}}) == {"decision": "allow"}

    # 5) PostToolUse de invoke_subagent(orchestrator) + limpeza de spec_wave
    assert dispatch_hook_event("post-tool", {"conversationId": topo_id, "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "orchestrator", "Workspace": str(wt2.resolve())}}, "toolResult": {"conversationId": sub3_post_id}}) == {}
    assert store.get_session_identity(sub3_post_id) == (sub3_post_id, "orchestrator") and store.get_parent_root_id(sub3_post_id) == topo_id
    assert dispatch_hook_event("post-tool", {"conversationId": topo_id, "workspacePaths": [str(ws)], "toolCall": {"name": "run_workflow", "args": {"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py"}}, "toolResult": "completed"}) == {}
    with closing(store.connect()) as conn:
        rem_wf = conn.execute("SELECT COUNT(*) FROM subagent_spawns WHERE parent_id = ? AND agent_role = 'sub_orchestrator_wf';", (topo_id,)).fetchone()[0]
        _assert_sqlite_ok(conn)
    assert rem_wf == 0


def test_c0039_03_session_start_race_runtime_log_binding_and_workspace_inherit_worktree(tmp_path: Path) -> None:
    """Fix B: corrida SessionStart->PreInvocation, runtime log binding (task-*.log/transcript) e workspace='inherit' em worktree."""
    ws_main, brain = tmp_path / "repo_fixb", tmp_path / "brain"
    (ws_main / ".git" / "worktrees" / "spec-0039-a").mkdir(parents=True)
    (ws_main / ".git" / "worktrees" / "spec-0039-b").mkdir(parents=True)
    (ws_main / "src").mkdir(parents=True)
    brain.mkdir()
    pdata = Path(os.environ["PLUGIN_DATA"])
    repo_hash = _compute_repo_hash(str(ws_main.resolve()))
    wt_a = pdata / "worktrees" / repo_hash / "spec-0039-a"
    wt_b = pdata / "worktrees" / repo_hash / "spec-0039-b"
    for wt, name in ((wt_a, "spec-0039-a"), (wt_b, "spec-0039-b")):
        (wt / "src").mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {ws_main / '.git' / 'worktrees' / name}\n", encoding="utf-8")

    store, ws_l = PresenceStoreAdapter(), [str(ws_main)]
    graph = PresenceGraphAdapter(store)
    repo_root, _ = resolve_repo_root(ws_l)
    topo_id, human_id = "topo-fixb-1000", "human-fixb-9999"
    sub_ss_id, sub_race_id = "sub-ss-fixb-1001", "sub-race-fixb-1002"
    sub_log_id, sub_tx_id, sub_late_log = "sub-log-fixb-1003", "sub-tx-fixb-1004", "sub-late-fixb-1005"

    dispatch_hook_event("session-start", {"conversationId": topo_id, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Onda Fix B"})
    dispatch_hook_event("session-start", {"conversationId": human_id, "workspacePaths": ws_l, "lastUserInput": "Humano na raiz"})

    # 1) Corrida SessionStart (sem is_workflow_child) -> PreInvocation (com is_workflow_child=True) promove parent_root_id em spawn 'sub_orchestrator_wf'
    dispatch_hook_event("session-start", {"conversationId": sub_race_id, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": ""})
    assert store.get_session_identity(sub_race_id) == (sub_race_id, "orchestrator") and store.get_parent_root_id(sub_race_id) == ""
    assert dispatch_hook_event("pre-tool", {"conversationId": topo_id, "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": {"name": "run_workflow", "args": {"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py"}}}) == {"decision": "allow"}
    assert graph.list_orchestrator_reconciliation_parents(sub_race_id, repo_root, time.time(), include_active_top=False) == [topo_id]
    dispatch_hook_event("pre-invocation", {"conversationId": sub_race_id, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": f"Spec Race\n{_FINISH_SUFFIX}"})
    assert store.get_session_identity(sub_race_id) == (sub_race_id, "orchestrator") and store.get_parent_root_id(sub_race_id) == topo_id

    # SessionStart sem is_workflow_child NÃO sequestra 'sub_orchestrator_wf'; PreInvocation com _FINISH_SUFFIX promove parent_root_id
    dispatch_hook_event("session-start", {"conversationId": sub_ss_id, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": ""})
    assert store.get_session_identity(sub_ss_id) == (sub_ss_id, "orchestrator") and store.get_parent_root_id(sub_ss_id) == ""
    dispatch_hook_event("pre-invocation", {"conversationId": sub_ss_id, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": f"Spec SS\n{_FINISH_SUFFIX}"})
    assert store.get_session_identity(sub_ss_id) == (sub_ss_id, "orchestrator") and store.get_parent_root_id(sub_ss_id) == topo_id

    # 2) antigravity_runtime_log_adapter vincula Sub-Orchestrator via task-*.log e transcript.jsonl + reconciliação SessionStart/PreInvocation
    (brain / topo_id / ".system_generated" / "tasks").mkdir(parents=True)
    (brain / topo_id / ".system_generated" / "tasks" / "task-3901.log").write_text(
        f"- [phase] Spec Wave\n- [agent:orchestrator] spec-0039-a: running ({sub_log_id})\nOutput:\ndone\n", encoding="utf-8",
    )
    (brain / topo_id / ".system_generated" / "logs").mkdir(parents=True)
    topo_tp = brain / topo_id / ".system_generated" / "logs" / "transcript.jsonl"
    topo_tp.write_text("\n".join([
        json.dumps({"step_index": 20, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"orchestrator"'}}, {"name": "invoke_subagent", "args": {"TypeName": '"orchestrator"'}}]}),
        json.dumps({"step_index": 21, "type": "GENERIC", "content": f'Created the following subagent: {{"conversationId": "{sub_tx_id}"}}'}),
        json.dumps({"step_index": 22, "type": "GENERIC", "content": f'Created the following subagent: {{"conversationId": "{topo_id}"}}'}),
    ]) + "\n", encoding="utf-8")

    tp_log = str(brain / sub_log_id / ".system_generated" / "logs" / "transcript.jsonl")
    tp_tx = str(brain / sub_tx_id / ".system_generated" / "logs" / "transcript.jsonl")
    assert resolve_child_role_from_parent_logs(tp_log, sub_log_id, [topo_id]) == (topo_id, "orchestrator")
    assert resolve_child_role_from_parent_logs(tp_tx, sub_tx_id, [topo_id]) == (topo_id, "orchestrator")
    assert resolve_post_tool_invoke_bindings_from_transcript(str(topo_tp), topo_id, step_idx=21) == [(sub_tx_id, "orchestrator")]

    # Limpa spawns para provar reconciliação puramente pelos logs do pai (SessionStart + pós-flush PreInvocation + PostToolUse)
    graph.clear_generic_workflow_spawns(topo_id, repo_root)
    dispatch_hook_event("session-start", {"conversationId": sub_log_id, "agentName": "orchestrator", "workspacePaths": ws_l, "transcriptPath": tp_log, "lastUserInput": ""})
    assert store.get_session_identity(sub_log_id) == (sub_log_id, "orchestrator") and store.get_parent_root_id(sub_log_id) == topo_id

    tp_late = str(brain / sub_late_log / ".system_generated" / "logs" / "transcript.jsonl")
    dispatch_hook_event("session-start", {"conversationId": sub_late_log, "agentName": "orchestrator", "workspacePaths": ws_l, "transcriptPath": tp_late, "lastUserInput": ""})
    assert store.get_parent_root_id(sub_late_log) == ""
    (brain / topo_id / ".system_generated" / "tasks" / "task-3902.log").write_text(f"- [phase] Spec Wave\n- [agent:orchestrator] spec-late: running ({sub_late_log})\n", encoding="utf-8")
    dispatch_hook_event("pre-invocation", {"conversationId": sub_late_log, "agentName": "orchestrator", "workspacePaths": ws_l, "transcriptPath": tp_late, "lastUserInput": f"Spec Late\n{_FINISH_SUFFIX}"})
    assert store.get_parent_root_id(sub_late_log) == topo_id

    assert dispatch_hook_event("post-tool", {"conversationId": topo_id, "workspacePaths": ws_l, "transcriptPath": str(topo_tp), "stepIdx": 21, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "orchestrator"}}}) == {}
    assert store.get_session_identity(sub_tx_id) == (sub_tx_id, "orchestrator") and store.get_parent_root_id(sub_tx_id) == topo_id

    # 3) Fluxo workspace='inherit': coder filho edita worktree spec-<id> sem falso bloqueio [PRESENCE-MESH] nem worktree duplicado
    coder_a, coder_b = "coder-inherit-a", "coder-inherit-b"
    SubagentBindingAdapter(store).bind_child_session(coder_a, sub_ss_id, "coder", time.time())
    SubagentBindingAdapter(store).bind_child_session(coder_b, sub_race_id, "coder", time.time())
    code_a = "# Role: policy\nVAL_A = 1\n"
    code_b = "# Role: policy\nVAL_B = 2\n"
    res_a = dispatch_hook_event("pre-tool", {"conversationId": coder_a, "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(wt_a / "src" / "feat_a.py"), "Content": code_a}}})
    res_b = dispatch_hook_event("pre-tool", {"conversationId": coder_b, "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(wt_b / "src" / "feat_b.py"), "Content": code_b}}})
    assert res_a == {"decision": "allow"} and res_b == {"decision": "allow"}
    assert sorted(p.name for p in (pdata / "worktrees" / repo_hash).iterdir()) == ["spec-0039-a", "spec-0039-b"]
    assert graph.get_effective_workspace_path(sub_ss_id, repo_root) == canonicalize_fs_path(wt_a)
    assert graph.get_effective_workspace_path(sub_race_id, repo_root) == canonicalize_fs_path(wt_b)

    # Irmãos em worktrees distintos não geram bloqueio PENDENTE entre si e PreInvocation com workspace='inherit' preserva wt_a
    peers_a = graph.list_active_peers(sub_ss_id, repo_root, time.time())
    assert not any(p["conversation_id"] == sub_race_id for p in peers_a)
    inv_a = dispatch_hook_event("pre-invocation", {"conversationId": sub_ss_id, "agentName": "orchestrator", "workspacePaths": ws_l})
    assert "PENDENTE — OBRIGATÓRIO CONTATAR" not in "\n".join(extract_injected_messages(inv_a))
    assert graph.get_effective_workspace_path(sub_ss_id, repo_root) == canonicalize_fs_path(wt_a)

    # Colisão real no MESMO worktree (coder_b tentando editar wt_a de sub_ss_id) bloqueia SEM criar worktree duplicado; edição na raiz com humano bloqueia
    deny_same_wt = dispatch_hook_event("pre-tool", {"conversationId": coder_b, "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(wt_a / "src" / "feat_a.py"), "Content": code_b}}})
    assert deny_same_wt["decision"] == "deny" and "[PRESENCE-MESH]" in deny_same_wt["reason"] and "[PRESENCE-WORKTREE]" not in deny_same_wt["reason"]
    deny_root = dispatch_hook_event("pre-tool", {"conversationId": coder_a, "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(ws_main / "src" / "root_mod.py"), "Content": code_a}}})
    assert deny_root["decision"] == "deny" and "[PRESENCE-MESH]" in deny_root["reason"]

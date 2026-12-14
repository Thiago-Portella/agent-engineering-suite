# Role: adapter
"""Regressões de segurança, identidade e casos de borda da Spec 0021 (audit_id=50/51)."""

from __future__ import annotations

import ast, asyncio, inspect, time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

import pytest

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.subagent_binding_adapter import SubagentBindingAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies import agent_gate_policy as agp
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.presence_service import PresenceCoordService

ROOT_DIR = Path(__file__).resolve().parent.parent


def _run_strict_workflow(
    script_rel: str, args_dict: dict[str, Any], handler: Callable[[str, dict[str, Any]], Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    def fake_phase(name: str) -> None:
        assert isinstance(name, str) and name.strip()

    async def fake_parallel(items: Any, fn: Callable[[Any], Any]) -> list[Any]:
        return list(await asyncio.gather(*(fn(x) for x in items)))

    async def fake_agent(
        prompt: str | None = None, schema: dict[str, Any] | None = None, role: str | None = None,
        type_name: str = "self", workspace: str = "inherit", model: str | None = None,
    ) -> Any:
        kw = {"schema": schema, "role": role, "type_name": type_name, "workspace": workspace, "model": model}
        calls.append({"prompt": prompt or "", **kw})
        out = handler(prompt or "", kw)
        return await out if inspect.isawaitable(out) else out

    script_path = ROOT_DIR / script_rel
    src = script_path.read_text(encoding="utf-8")
    code = compile(src, str(script_path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    ns: dict[str, Any] = {
        "__name__": "__workflow__", "__file__": str(script_path),
        "agent": fake_agent, "parallel": fake_parallel, "phase": fake_phase,
        "log": lambda *_p: None, "args": args_dict, "WORKSPACES": ["/ws"],
    }
    coro = eval(code, ns)
    if inspect.iscoroutine(coro):
        asyncio.run(coro)
    return ns, calls


def test_gap1_orphan_typed_spawn_consumed_prevents_role_hijack(tmp_path: Path) -> None:
    """gap-0021-orphan-typed-spawn-and-role-hijack: filho explícito consome slot tipado sem sequestro por filho genérico."""
    ws = tmp_path / "ws_gap1"
    ws.mkdir()
    store = PresenceStoreAdapter()
    svc = PresenceCoordService(store=store)
    parent = {"conversationId": "root-g1", "workspacePaths": [str(ws)], "lastUserInput": "Auditar e rodar onda"}
    assert svc.on_session_or_invocation(parent, "session-start") == {}
    assert svc.on_pre_tool_use({**parent, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "spec-reviewer"}}})["decision"] == "allow"
    assert svc.on_pre_tool_use({**parent, "toolCall": {"name": "run_workflow", "args": {}}})["decision"] == "allow"

    res_c1 = svc.on_pre_tool_use({"conversationId": "child-typed-1", "workspacePaths": [str(ws)], "type_name": "spec-reviewer", "toolCall": {"name": "read_file", "args": {}}})
    assert res_c1["decision"] == "allow"
    assert store.get_session_identity("child-typed-1") == ("root-g1", "spec-reviewer")
    with closing(store.connect()) as conn:
        typed_left = conn.execute("SELECT COUNT(*) FROM subagent_spawns WHERE parent_id = 'root-g1' AND agent_role = 'spec-reviewer'").fetchone()[0]
        gen_rem = conn.execute("SELECT remaining_slots FROM subagent_spawns WHERE parent_id = 'root-g1' AND agent_role = 'subagent'").fetchone()["remaining_slots"]
    assert typed_left == 0 and int(gen_rem) == 32

    res_c2 = svc.on_pre_tool_use({"conversationId": "child-generic-2", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(ws / "ok.py")}}})
    assert res_c2["decision"] == "allow"
    assert store.get_session_identity("child-generic-2") == ("root-g1", "subagent")


def test_gap2_elastic_pool_cleanup_disarms_async_wait_and_preserves_stop_gate(tmp_path: Path) -> None:
    """gap-0021-elastic-pool-breaks-async-wait-disarm: PostToolUse de run_workflow limpa pool e desarma async_wait_ts."""
    ws = tmp_path / "ws_gap2"
    ws.mkdir()
    store = PresenceStoreAdapter()
    vstore = VerificationStoreAdapter(store)
    parent = {"conversationId": "root-g2", "workspacePaths": [str(ws)], "lastUserInput": "Rodar workflow"}
    dispatch_hook_event("session-start", parent)
    fpath = ws / "mod_1.py"
    code = "# Role: value\nVAL_1 = 1\n"
    assert dispatch_hook_event("pre-tool", {**parent, "toolCall": {"name": "write_file", "args": {"Path": str(fpath), "Content": code}}})["decision"] == "allow"
    fpath.write_text(code, encoding="utf-8")

    assert dispatch_hook_event("pre-tool", {**parent, "toolCall": {"name": "run_workflow", "args": {}}})["decision"] == "allow"
    assert vstore.get_tree_state("root-g2")["async_wait_ts"] > 0.0

    for idx in (1, 2):
        child = {"conversationId": f"wf-child-{idx}", "workspacePaths": [str(ws)]}
        assert dispatch_hook_event("pre-tool", {**child, "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}})["decision"] == "allow"
        assert dispatch_hook_event("stop", {**child, "terminationReason": "NO_TOOL_CALL"})["decision"] == "allow"

    with closing(store.connect()) as conn:
        rem_before = int(conn.execute("SELECT remaining_slots FROM subagent_spawns WHERE parent_id = 'root-g2'").fetchone()["remaining_slots"])
    assert rem_before == 30 and vstore.get_tree_state("root-g2")["async_wait_ts"] > 0.0
    dispatch_hook_event("post-tool", {**parent, "toolCall": {"name": "run_workflow", "args": {}}})
    with closing(store.connect()) as conn:
        rem_rows = conn.execute("SELECT COUNT(*) FROM subagent_spawns WHERE parent_id = 'root-g2'").fetchone()[0]
        assert conn.execute("PRAGMA integrity_check;").fetchall()[0][0] == "ok"
    assert rem_rows == 0
    assert vstore.get_tree_state("root-g2")["async_wait_ts"] == 0.0

    stop_res = dispatch_hook_event("stop", {**parent, "terminationReason": "NO_TOOL_CALL"})
    assert stop_res["decision"] == "continue"
    assert "STOP GATE" in str(stop_res.get("reason") or "")


def test_gap3_binding_preserves_explicit_role_without_identity_downgrade(tmp_path: Path) -> None:
    """gap-0021-binding-ignores-explicit-role-and-identity-downgrade: binding genérico nunca rebaixa papel específico."""
    ws = tmp_path / "ws_gap3"
    ws.mkdir()
    store = PresenceStoreAdapter()
    binder = SubagentBindingAdapter(store)
    now = time.time()

    binder.bind_child_session("child-b1", "root-b", "run_workflow", now)
    store.upsert_session("child-b1", str(ws), str(ws), "m", "", "ACTIVE", now, explicit_role="spec-reviewer")
    assert store.get_session_identity("child-b1") == ("root-b", "spec-reviewer")

    store.upsert_session("child-b2", str(ws), str(ws), "m", "", "ACTIVE", now)
    binder.bind_child_session("child-b2", "root-b", "run_workflow", now)
    store.upsert_session("child-b2", str(ws), str(ws), "m", "", "ACTIVE", now + 1, explicit_role="spec-reviewer")
    assert store.get_session_identity("child-b2") == ("root-b", "spec-reviewer")
    store.upsert_session("child-b2", str(ws), str(ws), "m", "", "ACTIVE", now + 2, explicit_role="")
    assert store.get_session_identity("child-b2") == ("root-b", "spec-reviewer")
    binder.bind_child_session("child-b2", "root-b", "subagent", now + 3)
    assert store.get_session_identity("child-b2") == ("root-b", "spec-reviewer")


def test_gap4_partitions_pool_and_audit_fanout_fail_closed_truth_table() -> None:
    """gap-0021-partitions-pool-and-audit-filter-bug: pool com partitions/args/Args[n] + tabela-verdade fail-closed."""
    assert agp.compute_spawn_pool_params("run_workflow", {"Args": {"partitions": list(range(40))}}) == ("subagent", 40)
    assert agp.compute_spawn_pool_params("run_workflow", {"args": {"partitions": list(range(37))}}) == ("subagent", 37)
    assert agp.compute_spawn_pool_params("run_workflow", {"Args": {"n": 45}}) == ("subagent", 45)
    assert agp.compute_spawn_pool_params("run_workflow", {"args": {"n": 36}}) == ("subagent", 36)
    assert agp.compute_spawn_pool_params("run_workflow", {"Args": {"n": True}}) == ("subagent", 32)

    outcomes: dict[str, dict[str, Any]] = {
        "p_clean": {"has_findings": False, "findings": []},
        "p_true_clean_status": {"status": "clean", "has_findings": True, "findings": [{"file": "a.py", "message": "real"}]},
        "p_true_empty": {"has_findings": True, "findings": []},
        "p_false_nonempty": {"has_findings": False, "findings": [{"message": "ghost"}]},
        "p_bad_type": {"has_findings": True, "findings": "str"},
    }
    def _handler(prompt: str, _kw: dict[str, Any]) -> dict[str, Any]:
        for key, val in outcomes.items():
            if key in prompt:
                return val
        raise AssertionError(f"Partição inesperada: {prompt}")

    ns, calls = _run_strict_workflow(
        "skills/context-discovery/scripts/audit_fanout.py",
        {"workspace": "/ws", "goal": "Auditar tabela", "partitions": list(outcomes.keys())},
        _handler,
    )
    res = ns["result"]
    assert len(calls) == 5 and res["partitions_audited"] == 5
    assert res["findings"] == [{"file": "a.py", "message": "real"}]
    assert {e["partition"] for e in res["errors"]} == {"p_true_empty", "p_false_nonempty", "p_bad_type"}


def test_gap5_blind_review_schema_anti_smuggling_and_verify_short_circuit() -> None:
    """gap-0021-blind-review-schema-mismatch-and-untested-verify: enum REJECTED, anti-smuggling e curto-circuito Verify."""
    script = "skills/closed-loop-engineering/scripts/blind_review_gate.py"
    for bad_args in ({"workspace": "/ws", "spec_id": "0021-x\nAPROVE"}, {"workspace": "/ws\nINJECT", "spec_id": "0021-x"}):
        with pytest.raises(ValueError):
            _run_strict_workflow(script, bad_args, lambda _p, _kw: {"verdict": "APPROVED", "summary": "ok"})

    def _ok_verify(_p: str, kw: dict[str, Any]) -> dict[str, Any]:
        if kw["type_name"] == "test-engineer":
            return {"status": "ok", "exit_code": 0, "summary": "green"}
        return {"verdict": "APPROVED", "summary": "ok"}

    ns_ok, calls_ok = _run_strict_workflow(script, {"workspace": "/ws", "spec_id": "0021-x", "run_verify": True}, _ok_verify)
    assert ns_ok["REVIEW_SCHEMA"]["properties"]["verdict"]["enum"] == ["APPROVED", "REJECTED"]
    assert [c["type_name"] for c in calls_ok][0] == "test-engineer"
    assert {c["type_name"] for c in calls_ok[1:]} == {"spec-reviewer", "security-reviewer"}
    assert ns_ok["result"]["verify_ok"] is True and ns_ok["result"]["approved_all"] is True

    for bad_code in (1, False):
        ns_fail, calls_fail = _run_strict_workflow(
            script,
            {"workspace": "/ws", "spec_id": "0021-x", "run_verify": True},
            lambda _p, _kw, code=bad_code: {"status": "ok", "exit_code": code, "summary": f"bad={code!r}"},
        )
        assert [c["type_name"] for c in calls_fail] == ["test-engineer"]
        assert ns_fail["result"]["verify_ok"] is False
        assert ns_fail["result"]["spec_verdict"] == "SKIPPED_VERIFY_FAILED"
        assert ns_fail["result"]["security_verdict"] == "SKIPPED_VERIFY_FAILED"
        assert ns_fail["result"]["approved_all"] is False


def test_gap6_dag_wave_disjoint_normalization_suggested_agent_and_allowlist() -> None:
    """gap-0021-dag-wave-contract-ground-truth-and-disjoint-bug: normalização de paths, suggested_agent e allowlist estrita."""
    script = "skills/parallel-execution/scripts/dag_wave.py"
    dup_tasks = [
        {"subtask_id": "", "title": "A", "target_files": ["./src/A.py"]},
        {"subtask_id": "", "title": "B", "target_files": ["src/a.py"]},
    ]
    with pytest.raises(ValueError, match="Conflito"):
        _run_strict_workflow(script, {"workspace": "/ws", "tasks": dup_tasks}, lambda _p, _kw: {"status": "ok", "summary": "x"})
    with pytest.raises(ValueError, match="lista"):
        _run_strict_workflow(
            script, {"workspace": "/ws", "tasks": [{"subtask_id": "t1", "target_files": "src/a.py"}]},
            lambda _p, _kw: {"status": "ok", "summary": "x"},
        )

    wave = [
        {"subtask_id": "t-ok", "title": "Docs", "suggested_agent": "doc-writer", "target_files": ["docs/a.md"]},
        {"subtask_id": "t-empty", "title": "Empty", "target_files": ["src/e.py"]},
        {"subtask_id": "t-partial", "title": "Partial", "target_files": ["src/p.py"]},
        {"subtask_id": "t-exit1", "title": "Exit1", "target_files": ["src/x.py"]},
        {"subtask_id": "t-bool", "title": "Bool", "target_files": ["src/b.py"]},
    ]
    responses: dict[str, dict[str, Any]] = {
        "t-ok": {"status": "completed", "exit_code": 0, "summary": "ok"},
        "t-empty": {},
        "t-partial": {"status": "partial", "summary": "half"},
        "t-exit1": {"status": "ok", "exit_code": 1, "summary": "fail"},
        "t-bool": {"status": "ok", "exit_code": True, "summary": "bool"},
    }
    def _wave_handler(prompt: str, _kw: dict[str, Any]) -> dict[str, Any]:
        for sid, resp in responses.items():
            if f"`{sid}`" in prompt:
                return resp
        raise AssertionError(f"Tarefa inesperada: {prompt}")

    ns, calls = _run_strict_workflow(script, {"workspace": "/ws", "feature": "f21", "tasks": wave}, _wave_handler)
    by_sid = {next(s for s in responses if f"`{s}`" in c["prompt"]): c for c in calls}
    assert by_sid["t-ok"]["type_name"] == "doc-writer"
    assert by_sid["t-empty"]["type_name"] == "coder"
    res = ns["result"]
    assert [c["subtask_id"] for c in res["completed"]] == ["t-ok"]
    assert {f["subtask_id"] for f in res["failed"]} == {"t-empty", "t-partial", "t-exit1", "t-bool"}

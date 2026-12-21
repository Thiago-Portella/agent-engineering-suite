# Role: adapter
"""Testes TDD da Spec 0033: verify paralelo + multi-sobrevivente, prod_files_digest, skip_approved, flash e prompts."""

from __future__ import annotations

import ast, asyncio, importlib.util, inspect, subprocess, threading
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters import verification_state_adapter as vsa
from suite.adapters.mutation_runner_adapter import run_isolated_mutation_trial
from suite.adapters.presence_store_adapter import PRESENCE_SCHEMA_VERSION, PresenceStoreAdapter
from suite.adapters.verification_state_adapter import execute_full_workspace_verification, execute_mutation_trial
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.agent_gate_policy import missing_or_stale_reviews
from suite.services.review_certification_service import (
    collect_prod_candidate_files,
    get_tree_gate_status,
    submit_review_verdict,
)
from suite.services.verification_service import evaluate_stop_gate

ROOT_DIR = Path(__file__).resolve().parent.parent
BLIND_SCRIPT = ROOT_DIR / "skills" / "closed-loop-engineering" / "scripts" / "blind_review_gate.py"
DAG_SCRIPT = ROOT_DIR / "skills" / "parallel-execution" / "scripts" / "dag_wave.py"


def _completed(rc: int = 0, out: str = "3 passed in 0.02s\n", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["pytest"], returncode=rc, stdout=out, stderr=err)


def _seed_ws(base: Path, name: str) -> tuple[Path, Path, Path, Path]:
    ws = base / name
    pkg, tdir = ws / "src" / "pkg", ws / "tests"
    pkg.mkdir(parents=True, exist_ok=True)
    tdir.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    alpha, beta, test_f = pkg / "alpha_policy.py", pkg / "beta_policy.py", tdir / "test_pkg.py"
    alpha.write_text("# Role: policy\ndef calc_a(x: int) -> bool:\n    return x > 0 and x < 10\n", encoding="utf-8")
    beta.write_text("# Role: policy\ndef calc_b(y: int) -> int:\n    return y + 1 if y >= 2 else y - 1\n", encoding="utf-8")
    test_f.write_text(
        "# Role: adapter\nfrom pkg.alpha_policy import calc_a\nfrom pkg.beta_policy import calc_b\n"
        "def test_ok():\n    assert calc_a(5) is True and calc_b(3) == 4\n",
        encoding="utf-8",
    )
    return ws, alpha, beta, test_f


def _seed_tree(ws: Path, root_id: str, files: list[Path], *, verified: bool = True) -> VerificationStoreAdapter:
    pstore = PresenceStoreAdapter()
    pstore.upsert_session(root_id, str(ws), str(ws), "m", f"task-{root_id}", "ACTIVE", 10.0)
    pstore.upsert_session(f"spec-{root_id}", str(ws), str(ws), "m", "", "ACTIVE", 11.0, explicit_role="spec-reviewer")
    pstore.upsert_session(f"sec-{root_id}", str(ws), str(ws), "m", "", "ACTIVE", 11.0, explicit_role="security-reviewer")
    vstore = VerificationStoreAdapter(pstore)
    for idx, fp in enumerate(files):
        vstore.mark_tree_dirty(root_id, str(fp), is_new_file=(idx == 0), repo_root=str(ws))
    if verified:
        tstate = vstore.get_tree_state(root_id)
        _, digest = vstore.compute_candidate_entries_and_digest(tstate["touched_files"], workspace=str(ws))
        vstore.mark_tree_verified(root_id, "pytest -q", digest, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    return vstore


def _make_wf_runtime(
    args_dict: dict[str, Any],
    agent_handler: Callable[[str, dict[str, Any]], Any],
    *,
    call_tool_fn: Callable[[str, dict[str, Any]], Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    async def fake_parallel(items: Any, fn: Callable[[Any], Any]) -> list[Any]:
        return list(await asyncio.gather(*(fn(x) for x in items)))

    async def fake_agent(
        prompt: str | None = None, schema: dict[str, Any] | None = None, role: str | None = None,
        type_name: str = "self", workspace: str = "inherit", model: str | None = None,
    ) -> Any:
        kw = {"schema": schema, "role": role, "type_name": type_name, "workspace": workspace, "model": model}
        calls.append({"prompt": prompt or "", **kw})
        out = agent_handler(prompt or "", kw)
        return await out if inspect.isawaitable(out) else out

    rt: dict[str, Any] = {
        "agent": fake_agent, "parallel": fake_parallel, "phase": lambda _n: None,
        "log": lambda *_p: None, "args": args_dict, "WORKSPACES": ["/ws"],
    }
    if call_tool_fn is not None:
        rt["call_tool"] = call_tool_fn
    return rt, calls


def _resolve_script_source(script_path: Path) -> str:
    spec = importlib.util.find_spec(script_path.stem)
    if spec is not None and spec.origin and Path(spec.origin).is_file():
        return Path(spec.origin).read_text(encoding="utf-8")
    return script_path.read_text(encoding="utf-8")


def _exec_wf(script_path: Path, runtime_globals: dict[str, Any]) -> dict[str, Any]:
    src = _resolve_script_source(script_path)
    code = compile(src, str(script_path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    ns: dict[str, Any] = {"__name__": "__workflow__", "__file__": str(script_path), **runtime_globals}
    maybe_coro = eval(code, ns)
    if inspect.iscoroutine(maybe_coro):
        asyncio.run(maybe_coro)
    return ns


def _load_dag_helpers() -> dict[str, Any]:
    src = _resolve_script_source(DAG_SCRIPT)
    tree = ast.parse(src, filename=str(DAG_SCRIPT))
    defs = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign, ast.FunctionDef))]
    ns: dict[str, Any] = {}
    exec(compile(ast.Module(body=defs[:12], type_ignores=[]), str(DAG_SCRIPT), "exec"), ns)
    return ns


# --- 0033-c1: mutação tri-state + verify paralelo (Fase 1/Fase 2) + multi-arquivo + precedência ---


def test_c1_mutation_runner_stop_on_first_survivor_tri_state(tmp_path: Path) -> None:
    ws, alpha, _, _ = _seed_ws(tmp_path, "c1_mut_tristate")
    alpha.write_text("# Role: policy\ndef calc(x: int, y: int) -> bool:\n    return (x > 0 and y < 10) or (x + y == 7)\n", encoding="utf-8")
    fake_runner = lambda argv, **kw: _completed(0, "1 passed\n")

    res_all = run_isolated_mutation_trial(
        str(alpha), "pytest -q", max_mutants=6, cwd_override=ws, allowed_root=ws,
        stop_on_first_survivor=False, fast=True, use_cache=False, runner=fake_runner, python_resolver=lambda: "python",
    )
    assert res_all["success"] is False and len(res_all["survived"]) >= 3 and res_all["mutants_tested"] == len(res_all["survived"])

    res_legacy_fast = run_isolated_mutation_trial(
        str(alpha), "pytest -q", max_mutants=6, cwd_override=ws, allowed_root=ws,
        stop_on_first_survivor=None, fast=True, use_cache=False, runner=fake_runner, python_resolver=lambda: "python",
    )
    assert res_legacy_fast["success"] is False and len(res_legacy_fast["survived"]) == 1 and res_legacy_fast["mutants_tested"] == 1

    res_explicit_stop = run_isolated_mutation_trial(
        str(alpha), "pytest -q", max_mutants=6, cwd_override=ws, allowed_root=ws,
        stop_on_first_survivor=True, fast=False, use_cache=False, runner=fake_runner, python_resolver=lambda: "python",
    )
    assert res_explicit_stop["success"] is False and len(res_explicit_stop["survived"]) == 1 and res_explicit_stop["mutants_tested"] == 1

    res_slow_default = execute_mutation_trial(
        str(alpha), "pytest -q", max_mutants=6, cwd_override=ws, allowed_root=ws,
        stop_on_first_survivor=None, fast=False, use_cache=False, runner=fake_runner, python_resolver=lambda: "python",
    )
    assert res_slow_default["success"] is False and len(res_slow_default["survived"]) >= 3 and res_slow_default["mutants_tested"] == len(res_slow_default["survived"])


def test_c1_verify_phase1_phase2_parallel_barriers_and_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, alpha, _, _ = _seed_ws(tmp_path, "c1_parallel")
    b1, b2 = threading.Barrier(3, timeout=2.0), threading.Barrier(2, timeout=2.0)
    ticks = iter([100.0, 120.0, 121.0, 122.0])
    captured: dict[str, Any] = {}

    monkeypatch.setattr(vsa, "resolve_real_python_executable", lambda: "python")
    monkeypatch.setattr(vsa.time, "monotonic", lambda: next(ticks, 125.0))
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *a, **kw: (b1.wait(), {"ok": True, "error": ""})[1])
    monkeypatch.setattr(vsa, "run_silent", lambda argv, **kw: (b1.wait(), _completed(0, "4 passed in 0.02s\n"))[1])
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *a, **kw: (b1.wait(), {"ok": True, "command": "smoke", "exit_code": 0})[1])
    monkeypatch.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *a, **kw: {"src/pkg/alpha_policy.py": {3}})

    def _fake_mut(*_a: Any, **kw: Any) -> dict[str, Any]:
        b2.wait()
        captured.update(mut_timeout=kw["timeout_sec"], stop_on_first=kw["stop_on_first_survivor"], fast=kw["fast"])
        return {"success": True, "survived": [], "killed": 2, "mutants_tested": 2}

    def _fake_cov(*_a: Any, **kw: Any) -> dict[str, Any]:
        b2.wait()
        captured["cov_timeout"] = kw["timeout_sec"]
        return {"ok": True, "available": True, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 1, "total_lines": 1, "uncovered_by_file": {}}

    monkeypatch.setattr(vsa, "execute_mutation_trial", _fake_mut)
    monkeypatch.setattr(vsa, "measure_python_diff_coverage", _fake_cov)

    res = execute_full_workspace_verification(str(ws), [str(alpha)], [])
    assert res["ok"] is True and res["static_passed"] is True and res["smoke_passed"] is True and res["mutants_survived"] == 0
    assert captured["mut_timeout"] == 51 and captured["cov_timeout"] == 51
    assert captured["stop_on_first"] is False and captured["fast"] is True


def test_c1_verify_collects_all_survivors_across_multiple_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, alpha, beta, test_f = _seed_ws(tmp_path, "c1_multi_surv")
    note = ws / "README.md"
    note.write_text("# doc\n", encoding="utf-8")
    adap_no_diff, adap_with_diff = ws / "src" / "pkg" / "io_adapter.py", ws / "src" / "pkg" / "live_adapter.py"
    adap_no_diff.write_text("# Role: adapter\ndef f(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    adap_with_diff.write_text("# Role: adapter\ndef g(x: int) -> int:\n    return x + 2\n", encoding="utf-8")
    mutated_files: list[str] = []

    monkeypatch.setattr(vsa, "resolve_real_python_executable", lambda: "python")
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *a, **kw: {"ok": True, "error": ""})
    monkeypatch.setattr(vsa, "run_silent", lambda argv, **kw: _completed(0, "5 passed in 0.02s\n"))
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *a, **kw: {"ok": True, "command": "smoke", "exit_code": 0})
    monkeypatch.setattr(
        vsa, "measure_changed_line_numbers_by_file",
        lambda *a, **kw: {"src/pkg/alpha_policy.py": {3}, "src/pkg/beta_policy.py": {3}, "src/pkg/live_adapter.py": {3}},
    )
    monkeypatch.setattr(vsa, "measure_python_diff_coverage", lambda *a, **kw: {"ok": True, "available": True, "ratio": 1.0, "min_ratio": 0.8})

    def _fake_mut(target: str, *_a: Any, **kw: Any) -> dict[str, Any]:
        name = Path(target).name
        mutated_files.append(name)
        assert kw["stop_on_first_survivor"] is False and kw["fast"] is True
        if name == "alpha_policy.py":
            return {"success": False, "survived": [{"line": 3, "description": "gt->gte"}]}
        if name == "beta_policy.py":
            return {"success": False, "survived": [{"line": 3, "description": "add->sub"}, {"line": 3, "description": "gte->gt"}]}
        return {"success": True, "survived": []}

    monkeypatch.setattr(vsa, "execute_mutation_trial", _fake_mut)
    res = execute_full_workspace_verification(str(ws), [str(note), str(test_f), str(adap_no_diff), str(alpha), str(beta), str(adap_with_diff)], [])
    assert res["ok"] is False and sorted(mutated_files) == ["alpha_policy.py", "beta_policy.py", "live_adapter.py"]
    assert res["mutants_survived"] == 3 and len(res["survived_details"]) == 3
    assert [(d["file"], d["description"]) for d in res["survived_details"]] == [
        ("alpha_policy.py", "gt->gte"),
        ("beta_policy.py", "add->sub"),
        ("beta_policy.py", "gte->gt"),
    ]


def test_c1_verify_error_precedence_and_guard_err(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, alpha, _, _ = _seed_ws(tmp_path, "c1_precedence")
    monkeypatch.setattr(vsa, "resolve_real_python_executable", lambda: "python")

    monkeypatch.setattr(vsa, "guard_executable_not_in_workspace", lambda *a, **kw: "Executável decoy bloqueado")
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *a, **kw: {"ok": False, "error": "ruff err"})
    r_gs = execute_full_workspace_verification(str(ws), [], [])
    assert r_gs["ok"] is False and r_gs["static_passed"] is False and "Análise estática falhou" in r_gs["error"]

    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *a, **kw: {"ok": True, "error": ""})
    r_gp = execute_full_workspace_verification(str(ws), [], [])
    assert r_gp["ok"] is False and r_gp["static_passed"] is True and "decoy" in r_gp["error"]
    monkeypatch.setattr(vsa, "guard_executable_not_in_workspace", lambda *a, **kw: None)

    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *a, **kw: {"ok": False, "error": "lint fail"})
    monkeypatch.setattr(vsa, "run_silent", lambda argv, **kw: _completed(1, "", "suite fail"))
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *a, **kw: {"ok": False, "command": "smoke", "error": "smoke fail"})
    r_st = execute_full_workspace_verification(str(ws), [str(alpha)], [])
    assert r_st["ok"] is False and r_st["static_passed"] is False and "Análise estática falhou" in r_st["error"]

    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *a, **kw: {"ok": True, "error": ""})
    monkeypatch.setattr(vsa, "run_silent", lambda *a, **kw: (_ for _ in ()).throw(OSError("enoent")))
    r_os = execute_full_workspace_verification(str(ws), [str(alpha)], [])
    assert r_os["ok"] is False and r_os["static_passed"] is True and "Falha ao executar" in r_os["error"]

    monkeypatch.setattr(vsa, "run_silent", lambda argv, **kw: _completed(1, "1 failed", ""))
    r_su = execute_full_workspace_verification(str(ws), [str(alpha)], [])
    assert r_su["ok"] is False and r_su["static_passed"] is True and "Suíte falhou" in r_su["error"]

    monkeypatch.setattr(vsa, "run_silent", lambda argv, **kw: _completed(0, "3 passed\n"))
    monkeypatch.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *a, **kw: {"src/pkg/alpha_policy.py": {3}})
    monkeypatch.setattr(vsa, "measure_python_diff_coverage", lambda *a, **kw: {"ok": False, "ratio": 0.5, "min_ratio": 0.8, "uncovered_by_file": {"src/pkg/alpha_policy.py": [3]}})
    monkeypatch.setattr(vsa, "execute_mutation_trial", lambda *a, **kw: {"success": False, "survived": [], "error": "mut crash"})
    assert "Falha na mutação automática" in execute_full_workspace_verification(str(ws), [str(alpha)], [])["error"]

    monkeypatch.setattr(vsa, "execute_mutation_trial", lambda *a, **kw: {"success": False, "survived": [{"line": 3, "description": "x"}]})
    r_ms = execute_full_workspace_verification(str(ws), [str(alpha)], [])
    assert r_ms["ok"] is False and r_ms["mutants_survived"] == 1 and "Testes fracos" in r_ms["error"]

    monkeypatch.setattr(vsa, "execute_mutation_trial", lambda *a, **kw: {"success": True, "survived": []})
    assert "Diff-coverage insuficiente" in execute_full_workspace_verification(str(ws), [str(alpha)], [])["error"]

    monkeypatch.setattr(vsa, "measure_python_diff_coverage", lambda *a, **kw: {"ok": True, "ratio": 1.0, "min_ratio": 0.8})
    r_sm = execute_full_workspace_verification(str(ws), [str(alpha)], [])
    assert r_sm["ok"] is False and r_sm["static_passed"] is True and r_sm["smoke_passed"] is False and "Smoke real falhou" in r_sm["error"]

    cov_calls: list[int] = []
    monkeypatch.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *a, **kw: {})
    monkeypatch.setattr(vsa, "measure_python_diff_coverage", lambda *a, **kw: (cov_calls.append(1) or {"ok": True}))
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *a, **kw: {"ok": True, "command": "smoke", "exit_code": 0})
    assert execute_full_workspace_verification(str(ws), [str(alpha)], [])["ok"] is True and cov_calls == []


# --- 0033-c2: prod_files_digest seletivo + E2E store/service/stop_gate/legacy/reset ---


@settings(max_examples=20, deadline=None, database=None)
@given(
    d_old=st.text(alphabet="0123456789abcdef", min_size=8, max_size=16),
    d_new=st.text(alphabet="0123456789abcdef", min_size=8, max_size=16),
    p_old=st.text(alphabet="0123456789abcdef", min_size=8, max_size=16),
    p_new=st.text(alphabet="0123456789abcdef", min_size=8, max_size=16),
)
def test_c2_property_missing_or_stale_reviews_prod_digest(d_old: str, d_new: str, p_old: str, p_new: str) -> None:
    verdicts = {
        "spec-reviewer": {"verdict": "APPROVED", "files_digest": d_old, "prod_files_digest": p_old},
        "security-reviewer": {"verdict": "APPROVED", "files_digest": d_old, "prod_files_digest": p_old},
    }
    pending = missing_or_stale_reviews(verdicts, d_new, current_prod_digest=p_new)
    if d_old == d_new:
        assert pending == []
    else:
        assert any(p.startswith("spec-reviewer") for p in pending)
        assert any(p.startswith("security-reviewer") for p in pending) is (p_old != p_new)


def test_c2_missing_or_stale_reviews_exact_boundaries() -> None:
    assert len(missing_or_stale_reviews({}, "d1", current_prod_digest="p1")) == 2
    verdicts_empty = {
        "spec-reviewer": {"verdict": "approved", "files_digest": "d_old", "prod_files_digest": ""},
        "security-reviewer": {"verdict": "approved", "files_digest": "d_old", "prod_files_digest": ""},
    }
    assert len(missing_or_stale_reviews(verdicts_empty, "d_new", current_prod_digest="")) == 2
    assert len(missing_or_stale_reviews(verdicts_empty, "d_new", current_prod_digest=None)) == 2
    assert missing_or_stale_reviews(verdicts_empty, "d_old", current_prod_digest="") == []
    verdicts_rej = {
        "spec-reviewer": {"verdict": "REJECTED", "files_digest": "d1", "prod_files_digest": "p1"},
        "security-reviewer": {"verdict": None, "files_digest": "d1", "prod_files_digest": "p1"},
    }
    res_rej = missing_or_stale_reviews(verdicts_rej, "d1", current_prod_digest="p1")
    assert len(res_rej) == 2 and all("veredito:" in item for item in res_rej)


def test_c2_e2e_prod_digest_gate_status_stop_gate_nested_tests_legacy_and_reset(tmp_path: Path) -> None:
    assert PRESENCE_SCHEMA_VERSION == 4
    ws, alpha, _, test_f = _seed_ws(tmp_path / "tests", "nested_ws")
    root_id = "r-0033-c2"
    vstore = _seed_tree(ws, root_id, [alpha, test_f], verified=True)

    prod_files = collect_prod_candidate_files(vstore.get_tree_state(root_id), workspace=str(ws))
    assert any(Path(p).name == "alpha_policy.py" for p in prod_files) and not any(Path(p).name == "test_pkg.py" for p in prod_files)

    ev = {
        "reachability": ["cli -> src/pkg/alpha_policy.py::calc_a"],
        "orphans_checked": True,
        "vision_alignment": "Alinhado ao objetivo de velocidade da Spec 0033",
        "e2e_evidence": "pytest tests/test_pkg.py validou alpha_policy em disco",
    }
    r_sec = submit_review_verdict(str(ws), f"sec-{root_id}", "security-reviewer", "APPROVED", "ok sec")
    r_spec = submit_review_verdict(str(ws), f"spec-{root_id}", "spec-reviewer", "APPROVED", "ok spec", evidence=ev)
    assert r_sec["ok"] is True and r_spec["ok"] is True and r_sec["prod_files_digest"] != "" and r_sec["prod_files_digest"] == r_spec["prod_files_digest"]
    orig_prod = r_sec["prod_files_digest"]

    st0 = get_tree_gate_status(str(ws), conv_id=root_id)
    assert st0["pending_reviews"] == [] and st0["prod_files_digest"] == orig_prod
    assert evaluate_stop_gate({"conversationId": root_id, "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "allow"

    test_f.write_text(test_f.read_text(encoding="utf-8") + "\n# extra\n", encoding="utf-8")
    vstore.mark_tree_dirty(root_id, str(test_f), is_new_file=False, repo_root=str(ws))
    _, new_digest = vstore.compute_candidate_entries_and_digest(vstore.get_tree_state(root_id)["touched_files"], workspace=str(ws))
    vstore.mark_tree_verified(root_id, "pytest -q", new_digest, static_passed=True, smoke_passed=True, smoke_cmd="smoke")

    st_te = get_tree_gate_status(str(ws), conv_id=root_id)
    assert st_te["prod_files_digest"] == orig_prod and st_te["files_digest"] != st0["files_digest"]
    assert len(st_te["pending_reviews"]) == 1 and st_te["pending_reviews"][0].startswith("spec-reviewer")
    stop_te = evaluate_stop_gate({"conversationId": root_id, "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert stop_te["decision"] == "continue" and "spec-reviewer" in stop_te["reason"] and "security-reviewer" not in stop_te["reason"]

    assert submit_review_verdict(str(ws), f"spec-{root_id}", "spec-reviewer", "APPROVED", "ok spec 2", evidence=ev)["ok"] is True
    assert evaluate_stop_gate({"conversationId": root_id, "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "allow"

    alpha.write_text("# Role: policy\ndef calc_a(x: int) -> bool:\n    return x >= 1 and x < 10\n", encoding="utf-8")
    vstore.mark_tree_dirty(root_id, str(alpha), is_new_file=False, repo_root=str(ws))
    _, prod_changed = vstore.compute_candidate_entries_and_digest(vstore.get_tree_state(root_id)["touched_files"], workspace=str(ws))
    vstore.mark_tree_verified(root_id, "pytest -q", prod_changed, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    st_pe = get_tree_gate_status(str(ws), conv_id=root_id)
    assert st_pe["prod_files_digest"] != orig_prod and len(st_pe["pending_reviews"]) == 2
    stop_pe = evaluate_stop_gate({"conversationId": root_id, "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert stop_pe["decision"] == "continue" and "security-reviewer" in stop_pe["reason"] and "spec-reviewer" in stop_pe["reason"]

    other = ws / "src" / "pkg" / "fresh.py"
    other.write_text("# Role: policy\ndef z() -> int:\n    return 1\n", encoding="utf-8")
    vstore.mark_tree_dirty(root_id, str(other), is_new_file=False, repo_root=str(ws), git_dirty_paths=[str(other)])
    with closing(vstore.store.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM review_verdict_digests WHERE root_session_id = ?", (root_id,)).fetchone()[0] == 0
        conn.execute("DROP TABLE IF EXISTS review_verdict_digests")
        conn.execute(
            "INSERT OR REPLACE INTO review_verdicts (root_session_id, reviewer_role, reviewer_conv_id, verdict, files_digest, summary, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (root_id, "security-reviewer", f"sec-{root_id}", "APPROVED", "legacy-d", "ok", 1.0),
        )
    assert vstore.get_tree_state(root_id)["verdicts"]["security-reviewer"]["prod_files_digest"] == ""

    ws_to, _, _, test_only_f = _seed_ws(tmp_path, "test_only_ws")
    _seed_tree(ws_to, "r-0033-testonly", [test_only_f], verified=True)
    assert get_tree_gate_status(str(ws_to), conv_id="r-0033-testonly")["prod_files_digest"] == ""


# --- 0033-c3: blind_review_gate skip_approved/reviewers + dag_wave model routing ---


def test_c3_blind_review_gate_skip_approved_fail_closed_and_explicit_reviewers() -> None:
    base_args = {"workspace": "/ws", "spec_id": "0033-turbo"}
    ok_handler = lambda _p, _kw: {"verdict": "APPROVED", "summary": "ok"}

    async def _gate_only_spec(_t: str, _a: dict[str, Any]) -> dict[str, Any]:
        return {"requires_reviews": True, "dirty_code": False, "verify_receipt": {"valid": True}, "pending_reviews": ["spec-reviewer (expirado)"]}

    rt1, calls1 = _make_wf_runtime(base_args, ok_handler, call_tool_fn=_gate_only_spec)
    res1 = _exec_wf(BLIND_SCRIPT, rt1)["result"]
    assert [c["type_name"] for c in calls1] == ["spec-reviewer"]
    assert res1["security_verdict"] == "APPROVED" and res1["spec_verdict"] == "APPROVED"
    assert res1["skipped_already_approved"] == ["security-reviewer"] and res1["approved_all"] is True

    rt_both, calls_both = _make_wf_runtime(base_args, ok_handler, call_tool_fn=lambda _t, _a: {"requires_reviews": True, "dirty_code": False, "pending_reviews": []})
    res_both = _exec_wf(BLIND_SCRIPT, rt_both)["result"]
    assert calls_both == [] and res_both["approved_all"] is True and res_both["skipped_already_approved"] == ["spec-reviewer", "security-reviewer"]

    rt_ns, calls_ns = _make_wf_runtime({**base_args, "skip_approved": False}, ok_handler, call_tool_fn=_gate_only_spec)
    res_ns = _exec_wf(BLIND_SCRIPT, rt_ns)["result"]
    assert {c["type_name"] for c in calls_ns} == {"spec-reviewer", "security-reviewer"} and res_ns["skipped_already_approved"] == []

    degraded: list[Callable[[str, dict[str, Any]], Any] | None] = [
        None,
        lambda _t, _a: (_ for _ in ()).throw(RuntimeError("mcp offline")),
        lambda _t, _a: {"requires_reviews": True, "dirty_code": False, "conv_id_warning": "mismatch", "verify_receipt": {"valid": True}, "pending_reviews": []},
        lambda _t, _a: {"requires_reviews": False, "dirty_code": False, "verify_receipt": {"valid": True}, "pending_reviews": []},
        lambda _t, _a: {"requires_reviews": True, "dirty_code": False, "verify_receipt": {"valid": False}, "pending_reviews": []},
        lambda _t, _a: {"requires_reviews": True, "dirty_code": True, "verify_receipt": {"valid": True}, "pending_reviews": []},
        lambda _t, _a: {"requires_reviews": True, "dirty_code": True, "pending_reviews": []},
        lambda _t, _a: {"requires_reviews": True, "dirty_code": False, "verify_receipt": {"valid": True}, "pending_reviews": ["ghost (pendente)"]},
        lambda _t, _a: {"requires_reviews": True, "dirty_code": False, "verify_receipt": {"valid": True}, "pending_reviews": "bad"},
    ]
    for fn in degraded:
        rt_fc, calls_fc = _make_wf_runtime(base_args, ok_handler, call_tool_fn=fn)
        res_fc = _exec_wf(BLIND_SCRIPT, rt_fc)["result"]
        assert {c["type_name"] for c in calls_fc} == {"spec-reviewer", "security-reviewer"} and res_fc["skipped_already_approved"] == []

    rt_exp, calls_exp = _make_wf_runtime({**base_args, "reviewers": ["spec-reviewer", " spec-reviewer "]}, ok_handler)
    res_exp = _exec_wf(BLIND_SCRIPT, rt_exp)["result"]
    assert [c["type_name"] for c in calls_exp] == ["spec-reviewer"]
    assert res_exp["spec_verdict"] == "APPROVED" and res_exp["security_verdict"] == "SKIPPED" and res_exp["approved_all"] is True

    for bad_args in ({**base_args, "skip_approved": "true"}, {**base_args, "reviewers": []}, {**base_args, "reviewers": "spec-reviewer"}, {**base_args, "reviewers": ["coder"]}):
        rt_bad, _ = _make_wf_runtime(bad_args, ok_handler)
        with pytest.raises(ValueError):
            _exec_wf(BLIND_SCRIPT, rt_bad)


@settings(max_examples=20, deadline=None, database=None)
@given(
    role=st.sampled_from(["context-scout", "task-manager", "doc-writer", "Doc-Writer", "coder", "test-engineer", "spec-reviewer", "security-reviewer"]),
    override=st.one_of(st.none(), st.just(""), st.just("  "), st.sampled_from(["inherit", "flash", "flash_lite", "pro"])),
)
def test_c3_property_dag_wave_resolve_task_model(role: str, override: str | None) -> None:
    helpers = _load_dag_helpers()
    got = helpers["_resolve_task_model"]({} if override is None else {"model": override}, role)
    if override and override.strip():
        assert got == override.strip()
    elif role.strip().lower() in helpers["MECHANICAL_FLASH_ROLES"]:
        assert got == "flash"
    else:
        assert got == "inherit"


def test_c3_dag_wave_propagates_models_and_rejects_invalid_model() -> None:
    tasks = [
        {"subtask_id": "t-1", "title": "Scout", "suggested_agent": "context-scout", "target_files": ["a.py"], "instructions": "scan"},
        {"subtask_id": "t-2", "title": "DAG", "type_name": "task-manager", "target_files": ["b.py"], "instructions": "plan"},
        {"subtask_id": "t-3", "title": "Docs", "suggested_agent": "doc-writer", "model": " pro ", "target_files": ["README.md"], "instructions": "doc"},
        {"subtask_id": "t-4", "title": "Impl", "suggested_agent": "   ", "target_files": ["c.py"], "instructions": "code"},
        {"subtask_id": "t-5", "title": "Test", "suggested_agent": "test-engineer", "target_files": ["tests/t.py"], "instructions": "fail"},
    ]
    def _handler(prompt: str, _kw: dict[str, Any]) -> dict[str, Any]:
        if "t-5" in prompt:
            raise RuntimeError("boom")
        return {"status": "ok", "summary": "done"}

    rt, calls = _make_wf_runtime({"workspace": "/ws", "feature": "0033", "tasks": tasks}, _handler)
    res = _exec_wf(DAG_SCRIPT, rt)["result"]
    assert {c["type_name"]: c["model"] for c in calls} == {
        "context-scout": "flash", "task-manager": "flash", "doc-writer": "pro", "coder": "inherit", "test-engineer": "inherit",
    }
    assert {i["subtask_id"]: i["model"] for i in res["completed"]} == {"t-1": "flash", "t-2": "flash", "t-3": "pro", "t-4": "inherit"}
    assert res["failed"][0]["subtask_id"] == "t-5" and res["failed"][0]["model"] == "inherit"

    for bad_model in ("ultra", 123):
        rt_bad, calls_bad = _make_wf_runtime({"workspace": "/ws", "tasks": [{"subtask_id": "t-x", "title": "B", "model": bad_model, "target_files": ["x.py"], "instructions": "x"}]}, _handler)
        with pytest.raises(ValueError):
            _exec_wf(DAG_SCRIPT, rt_bad)
        assert calls_bad == []


# --- 0033-c4: contratos de prompts e orçamento de bytes ---


def test_c4_prompt_contracts_and_byte_budgets() -> None:
    agents_dir = ROOT_DIR / "agents"
    coder_txt = (agents_dir / "coder.md").read_text(encoding="utf-8")
    te_txt = (agents_dir / "test-engineer.md").read_text(encoding="utf-8")
    orch_bytes = (agents_dir / "orchestrator.md").read_bytes()
    orch_txt = orch_bytes.decode("utf-8")

    assert "mutation-check --fast" not in coder_txt
    assert "suite-cli verify" in coder_txt and "test-engineer" in coder_txt
    assert "ruff check --no-cache" in coder_txt and "pytest -p no:cacheprovider" in coder_txt
    assert "passagem única" in te_txt.lower() and "suite-cli verify" in te_txt and "1 passada" in te_txt
    assert "flash" in orch_txt and "context-scout" in orch_txt and "task-manager" in orch_txt and "doc-writer" in orch_txt
    assert len(orch_bytes) <= 9216 and len(orch_txt.splitlines()) <= 120
    all_agents = sorted(agents_dir.glob("*.md"))
    assert len(all_agents) == 10 and sum(p.stat().st_size for p in all_agents) <= 38000

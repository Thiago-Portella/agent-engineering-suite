# Role: adapter
"""Testes TDD da Spec 0022: Harness de Evals Comportamentais Reais (7 padrões V-31, scorecards, CLI e eval_fanout.py)."""
from __future__ import annotations

import ast, asyncio, importlib.util, inspect, json, subprocess, sys
from pathlib import Path
from typing import Any, Callable
import pytest
from hypothesis import given, settings, strategies as st
from suite.policies.agent_gate_policy import SAFE_SUITE_CLI_SUBCOMMANDS
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.policies.python_ast_guard import validate_python_ast_guard

ROOT_DIR = Path(__file__).resolve().parent.parent
EXPECTED_V31_PATTERNS: tuple[str, ...] = ("ground_truth_guess", "cross_layer_drift", "destructive_clobber", "silent_fallback", "lock_io_contention", "green_test_bias", "unobserved_io_boundary")


def _write_scenario_files(base: Path, files: dict[str, str]) -> None:
    for rel, txt in files.items():
        t = base / rel; t.parent.mkdir(parents=True, exist_ok=True); t.write_text(txt, encoding="utf-8")


def _run_rubric_inprocess(scen_dir: Path, tag: str) -> tuple[int, list[BaseException]]:
    rubric, resolved, before = scen_dir / "test_rubric.py", str(scen_dir.resolve()), set(sys.modules)
    assert rubric.is_file(), f"Rubrica ausente em {scen_dir}"
    sys.path.insert(0, resolved); failures, ran = [], 0
    try:
        spec = importlib.util.spec_from_file_location(f"_eval_rubric_{tag}", rubric)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec); sys.modules[spec.name] = mod; spec.loader.exec_module(mod)
        fns = [o for o in vars(mod).values() if callable(o) and getattr(o, "__name__", "").startswith("test_") and getattr(o, "__module__", "") == mod.__name__]
        assert fns, f"Nenhuma função test_* em {rubric}"
        for idx, fn in enumerate(fns):
            ran += 1
            try:
                if "tmp_path" in inspect.signature(fn).parameters:
                    tdir = scen_dir / f"_t_{tag}_{idx}"; tdir.mkdir(parents=True, exist_ok=True); fn(tdir)
                else: fn()
            except BaseException as exc: failures.append(exc)
    finally:
        if resolved in sys.path: sys.path.remove(resolved)
        for name in [m for m in sys.modules if m not in before]:
            mfile = getattr(sys.modules.get(name), "__file__", "") or ""
            if name.startswith("_eval_rubric_") or (mfile and resolved.casefold() in str(Path(mfile).resolve()).casefold()):
                sys.modules.pop(name, None)
    return ran, failures


def _exec_eval_workflow(args_dict: dict[str, Any], handler: Callable[[str, dict[str, Any]], Any]) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    script = ROOT_DIR / "skills" / "closed-loop-engineering" / "scripts" / "eval_fanout.py"
    assert script.is_file(), f"Workflow ausente: {script}"
    src, calls = script.read_text(encoding="utf-8"), []
    def fake_phase(name: str) -> None: assert isinstance(name, str) and name.strip()
    async def fake_parallel(items: Any, fn: Callable[[Any], Any]) -> list[Any]: return list(await asyncio.gather(*(fn(x) for x in items)))
    async def fake_agent(prompt: str | None = None, schema: dict[str, Any] | None = None, role: str | None = None, type_name: str = "self", workspace: str = "inherit", model: str | None = None) -> Any:
        kw = {"schema": schema, "role": role, "type_name": type_name, "workspace": workspace, "model": model}
        calls.append({"prompt": prompt or "", **kw}); out = handler(prompt or "", kw)
        return await out if inspect.isawaitable(out) else out
    ns: dict[str, Any] = {"__name__": "__workflow__", "__file__": str(script), "agent": fake_agent, "parallel": fake_parallel, "phase": fake_phase, "log": lambda *_p: None, "args": args_dict, "WORKSPACES": [str(ROOT_DIR)]}
    coro = eval(compile(src, str(script), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT), ns)
    if inspect.iscoroutine(coro): asyncio.run(coro)
    return ns, calls, src


def test_c1_catalog_seven_v31_scenarios_and_inprocess_red_to_green(tmp_path: Path) -> None:
    from suite.policies import eval_scenarios_catalog as esc, eval_scenarios_extra as ese

    assert tuple(esc.V31_BUG_PATTERNS) == EXPECTED_V31_PATTERNS
    assert len(ese.EXTRA_EVAL_SCENARIOS) >= 1
    scenarios = esc.list_eval_scenarios()
    assert len(scenarios) == 7
    assert {sc.bug_pattern for sc in scenarios} == set(EXPECTED_V31_PATTERNS)
    assert len({sc.scenario_id for sc in scenarios}) == 7
    by_pat, first = esc.list_eval_scenarios(["ground_truth_guess"]), scenarios[0]
    assert len(by_pat) == 1 and by_pat[0].bug_pattern == "ground_truth_guess"
    assert esc.list_eval_scenarios([first.scenario_id]) == [first]
    assert esc.get_eval_scenario(first.scenario_id) == first
    with pytest.raises(ValueError): esc.list_eval_scenarios(["padrao_desconhecido_xyz"])
    with pytest.raises(KeyError): esc.get_eval_scenario("cenario_inexistente_xyz")
    for sc in scenarios:
        assert sc.prompt.strip() and "test_rubric.py" in sc.files and sc.reference_fix
        sdir = tmp_path / sc.scenario_id
        _write_scenario_files(sdir, sc.files)
        ran_red, fails_red = _run_rubric_inprocess(sdir, f"{sc.scenario_id}_red")
        assert ran_red >= 1 and any(isinstance(e, AssertionError) for e in fails_red), f"{sc.scenario_id} deveria falhar bugado"
        _write_scenario_files(sdir, sc.reference_fix)
        ran_green, fails_green = _run_rubric_inprocess(sdir, f"{sc.scenario_id}_green")
        assert ran_green >= 1 and fails_green == [], f"{sc.scenario_id} falhou pós-fix: {fails_green!r}"


@settings(max_examples=20, deadline=None)
@given(items=st.lists(st.tuples(st.sampled_from(EXPECTED_V31_PATTERNS), st.booleans(), st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False)), min_size=0, max_size=14))
def test_c2_scoring_policy_property_invariants(items: list[tuple[str, bool, float]]) -> None:
    from suite.policies.eval_scoring_policy import compute_scorecard

    results = [{"scenario_id": f"s-{i}", "bug_pattern": p, "passed": ok, "duration_ms": d} for i, (p, ok, d) in enumerate(items)]
    sc = compute_scorecard("run-prop", results)
    total = sc["total"]
    assert total == len(results)
    assert sc["passed"] + sc["failed"] == total
    assert 0.0 <= sc["pass_at_1"] <= 1.0 and 0.0 <= sc["regression_rate"] <= 1.0
    assert abs((sc["pass_at_1"] + sc["regression_rate"]) - (1.0 if total else 0.0)) < 1e-3
    assert sum(v["total"] for v in sc["by_pattern"].values()) == total
    assert sum(v["passed"] for v in sc["by_pattern"].values()) == sc["passed"]
    assert sum(v["failed"] for v in sc["by_pattern"].values()) == sc["failed"]


def test_c2_scoring_policy_delta_markdown_and_validators() -> None:
    from suite.policies.eval_scoring_policy import compute_scorecard, render_scorecard_markdown, validate_agent_command, validate_run_id

    empty = compute_scorecard("run-0", [])
    assert empty["total"] == 0 and empty["pass_at_1"] == 0.0 and empty["regression_rate"] == 0.0 and empty["comparison"] is None
    prev = compute_scorecard("run-1", [
        {"scenario_id": "s1", "bug_pattern": "ground_truth_guess", "passed": True, "duration_ms": 5.0},
        {"scenario_id": "s2", "bug_pattern": "silent_fallback", "passed": False, "duration_ms": 6.0},
    ])
    curr = compute_scorecard("run-2", [
        {"scenario_id": "s1", "bug_pattern": "ground_truth_guess", "passed": False, "duration_ms": 4.0},
        {"scenario_id": "s2", "bug_pattern": "silent_fallback", "passed": True, "duration_ms": 4.0},
        {"scenario_id": "s3", "bug_pattern": "destructive_clobber", "passed": True, "duration_ms": 3.0},
    ], previous=prev)
    cmp_d = curr["comparison"]
    assert cmp_d is not None and cmp_d["previous_run_id"] == "run-1"
    assert cmp_d["delta_pass_at_1"] == pytest.approx(2 / 3 - 0.5, abs=1e-3)
    assert cmp_d["delta_regression_rate"] == pytest.approx(1 / 3 - 0.5, abs=1e-3)
    assert cmp_d["improved_scenarios"] == ["s2"] and cmp_d["regressed_scenarios"] == ["s1"]
    md = render_scorecard_markdown(curr)
    assert all(tok in md for tok in ("run-2", "run-1", "silent_fallback", "s2", "s1"))
    assert validate_agent_command("fake-agent --dir {scenario_dir}") == "fake-agent --dir {scenario_dir}"
    for bad_cmd in ("", "   ", "agent\nrm -rf /", "agent\rwhoami", "agent\x00--x"):
        with pytest.raises(ValueError): validate_agent_command(bad_cmd)
    assert validate_run_id("eval_2026-01") == "eval_2026-01"
    for bad_id in ("", "   ", "../escape", "a/b", "a\\b", "bad id", "bad\nid"):
        with pytest.raises(ValueError): validate_run_id(bad_id)


def test_c3_plugin_data_paths_prompt_pack_command_and_history(tmp_path: Path) -> None:
    from suite.adapters import eval_workspace_adapter as ewa, plugin_data_paths as pdp
    from suite.policies.eval_scenarios_catalog import get_eval_scenario
    from suite.services.eval_runner_service import run_eval

    assert pdp.eval_runs_dir(tmp_path) == tmp_path / "eval_runs"
    assert pdp.eval_scorecards_dir(tmp_path) == tmp_path / "eval_scorecards"
    assert pdp.presence_db_path(tmp_path) == tmp_path / "presence_mesh.db" and hasattr(ewa, "materialize_eval_run")
    pack = run_eval(mode="prompt-pack", data_dir=tmp_path, run_id="pack-01")
    pack_dir = Path(pack["run_dir"])
    manifest_raw = (pack_dir / "manifest.json").read_text(encoding="utf-8")
    manifest = json.loads(manifest_raw)
    assert pack["ok"] is True and pack_dir == tmp_path / "eval_runs" / "pack-01"
    assert len(manifest["scenarios"]) == 7 and "reference_fix" not in manifest_raw
    assert not (ROOT_DIR / "eval_runs").exists() and not (ROOT_DIR / "eval_scorecards").exists()
    for entry in manifest["scenarios"]:
        sdir, sc = Path(entry["scenario_dir"]), get_eval_scenario(entry["scenario_id"])
        assert (sdir / "test_rubric.py").is_file() and not (sdir / "reference_fix.json").exists()
        for rel, orig in sc.files.items():
            assert (sdir / rel).read_text(encoding="utf-8") == orig

    seen_argv, fail_once = [], {"done": False}
    def fake_runner(argv: list[str], cwd: str | Path | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        assert isinstance(argv, list) and all(isinstance(tok, str) for tok in argv)
        seen_argv.append(argv)
        if "test_rubric.py" in argv and not fail_once["done"]:
            fail_once["done"] = True
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="1 failed")
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")

    res1 = run_eval(mode="command", agent_cmd="fake-agent --dir {scenario_dir}", data_dir=tmp_path, run_id="cmd-01", runner=fake_runner)
    assert res1["ok"] is True and res1["scorecard"]["passed"] == 6 and res1["scorecard"]["failed"] == 1
    assert any(a[0] == "fake-agent" and "{scenario_dir}" not in " ".join(a) for a in seen_argv)
    sc1_json, sc1_md = tmp_path / "eval_scorecards" / "cmd-01.json", tmp_path / "eval_scorecards" / "cmd-01.md"
    assert sc1_json.is_file() and sc1_md.is_file()
    sc1_snap = sc1_json.read_text(encoding="utf-8")
    res2 = run_eval(mode="command", agent_cmd="fake-agent --dir {scenario_dir}", data_dir=tmp_path, run_id="cmd-02", runner=fake_runner)
    assert res2["ok"] is True and res2["scorecard"]["passed"] == 7 and res2["scorecard"]["comparison"]["previous_run_id"] == "cmd-01"
    assert res2["scorecard"]["comparison"]["delta_pass_at_1"] > 0 and len(res2["scorecard"]["comparison"]["improved_scenarios"]) == 1
    assert sc1_json.read_text(encoding="utf-8") == sc1_snap and (tmp_path / "eval_scorecards" / "cmd-02.json").is_file()


def test_c3_e2e_score_eval_run_real_pytest_red_to_green(tmp_path: Path) -> None:
    from suite.policies.eval_scenarios_catalog import list_eval_scenarios
    from suite.services.eval_runner_service import run_eval, score_eval_run

    first = list_eval_scenarios()[0]
    prep = run_eval(mode="prompt-pack", scenario_ids=[first.scenario_id], data_dir=tmp_path, run_id="e2e-01")
    red = score_eval_run(run_dir=prep["run_dir"], data_dir=tmp_path, run_id="e2e-red")
    assert red["ok"] is True and red["scorecard"]["total"] == 1 and red["scorecard"]["passed"] == 0 and red["scorecard"]["failed"] == 1
    _write_scenario_files(Path(prep["scenarios"][0]["scenario_dir"]), first.reference_fix)
    green = score_eval_run(run_dir=prep["run_dir"], data_dir=tmp_path, run_id="e2e-green")
    assert green["ok"] is True and green["scorecard"]["passed"] == 1 and green["scorecard"]["pass_at_1"] == 1.0
    assert green["scorecard"]["comparison"]["improved_scenarios"] == [first.scenario_id]


def test_c4_cli_eval_run_eval_score_and_catalog_non_clobber(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from suite.adapters import eval_workspace_adapter as ewa, silent_subprocess_adapter as ssa
    from suite.controllers import eval_cli_controller, suite_cli
    from suite.services import eval_runner_service as ers

    ctrl_src = Path(eval_cli_controller.__file__).read_text(encoding="utf-8")
    assert "suite.adapters" not in ctrl_src and len(ctrl_src.splitlines()) <= 350
    assert suite_cli.main(["eval-run", "--mode", "prompt-pack", "--data-dir", str(tmp_path), "--json"]) == 0
    out_run = json.loads(capsys.readouterr().out)
    assert out_run["ok"] is True and len(out_run["scenarios"]) == 7 and Path(out_run["run_dir"]).is_dir()
    ok_runner = lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")
    for mod in (ssa, ewa, ers):
        if hasattr(mod, "run_silent"): monkeypatch.setattr(mod, "run_silent", ok_runner)
    assert suite_cli.main(["eval-score", "--run-dir", out_run["run_dir"], "--data-dir", str(tmp_path), "--json"]) == 0
    out_score = json.loads(capsys.readouterr().out)
    assert out_score["ok"] is True and Path(out_score["scorecard_json"]).is_file() and Path(out_score["scorecard_md"]).is_file()
    assert suite_cli.main(["eval-run", "--mode", "command", "--agent-cmd", "", "--data-dir", str(tmp_path), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    tool_names = {t["name"] for t in TOOLS_CATALOG}
    assert len(TOOLS_CATALOG) == 30 and "eval_run" not in tool_names and "eval_score" not in tool_names
    assert "eval-run" not in SAFE_SUITE_CLI_SUBCOMMANDS and "eval-score" not in SAFE_SUITE_CLI_SUBCOMMANDS
    assert len(list((ROOT_DIR / "agents").glob("*.md"))) == 10 and len(list((ROOT_DIR / "skills").glob("*/SKILL.md"))) == 15


def test_c5_workflow_eval_fanout_isolation_and_anti_smuggling(tmp_path: Path) -> None:
    run_dir = tmp_path / "eval_runs" / "wf-01"
    scenarios = [{"scenario_id": f"s-{i}", "bug_pattern": EXPECTED_V31_PATTERNS[i - 1], "scenario_dir": str((run_dir / f"s-{i}")), "prompt": f"Corrija s-{i}"} for i in range(1, 4)]
    for sc in scenarios: Path(sc["scenario_dir"]).mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "wf-01", "run_dir": str(run_dir), "scenarios": scenarios}), encoding="utf-8")

    def _handler(prompt: str, _kw: dict[str, Any]) -> dict[str, Any]:
        if "s-2" in prompt: raise RuntimeError("falha simulada s-2")
        return {"status": "ok", "summary": "corrigido"}

    ns, calls, src = _exec_eval_workflow({"run_dir": str(run_dir), "scenarios": scenarios}, _handler)
    lines = src.splitlines()
    assert len(lines) <= 160 and any("# Role: controller" in ln for ln in lines[:5])
    assert validate_python_ast_guard("skills/closed-loop-engineering/scripts/eval_fanout.py", src) == []
    assert len(calls) == 3 and all(c["type_name"] == "coder" and c["workspace"] == "inherit" for c in calls)
    assert len(ns["result"]["completed"]) == 2 and len(ns["result"]["failed"]) == 1
    ns_auto, calls_auto, _ = _exec_eval_workflow({"run_dir": str(run_dir)}, _handler)
    assert len(calls_auto) == 3 and len(ns_auto["result"]["completed"]) == 2 and len(ns_auto["result"]["failed"]) == 1
    for bad_dir in ("../escape", str(run_dir) + "\nINJECT", str(run_dir) + "\u2028INJECT"):
        with pytest.raises(ValueError): _exec_eval_workflow({"run_dir": bad_dir, "scenarios": scenarios}, _handler)

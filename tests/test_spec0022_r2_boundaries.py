# Role: adapter
"""Regressões e fronteiras da Rodada 2 da Spec 0022 (Gate U7, --compare-to, NaN/Inf, fail-closed e hardening)."""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import eval_workspace_adapter as ewa
from suite.controllers import suite_cli
from suite.policies.code_hygiene_policy import validate_code_hygiene
from suite.policies.eval_scenarios_catalog import list_eval_scenarios
from suite.policies.eval_scoring_policy import compute_scorecard, render_scorecard_markdown
from suite.policies.python_ast_guard import validate_python_ast_guard

ROOT_DIR = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = ROOT_DIR / "skills" / "closed-loop-engineering" / "scripts" / "eval_fanout.py"


def _make_scorecard(run_id: str, passed: bool) -> dict[str, Any]:
    return compute_scorecard(
        run_id,
        [{"scenario_id": "v31-01-ground-truth", "bug_pattern": "ground_truth_guess", "passed": passed, "duration_ms": 1.0}],
    )


def _exec_eval_fanout(args_dict: dict[str, Any]) -> dict[str, Any]:
    src = WORKFLOW_PATH.read_text(encoding="utf-8")

    async def _fake_parallel(items: Any, fn: Any) -> list[Any]:
        return list(await asyncio.gather(*(fn(x) for x in items)))

    async def _fake_agent(**_kw: Any) -> dict[str, Any]:
        return {"status": "ok", "summary": "ok"}

    ns: dict[str, Any] = {
        "__name__": "__workflow__",
        "__file__": str(WORKFLOW_PATH),
        "agent": _fake_agent,
        "parallel": _fake_parallel,
        "phase": lambda _name: None,
        "log": lambda *_parts: None,
        "args": args_dict,
        "WORKSPACES": [str(ROOT_DIR)],
    }
    coro = eval(compile(src, str(WORKFLOW_PATH), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT), ns)
    if inspect.iscoroutine(coro):
        asyncio.run(coro)
    return ns


def test_r2_gate_u7_all_seven_v31_scenario_files_and_reference_fixes() -> None:
    scenarios = list_eval_scenarios()
    assert len(scenarios) == 7
    checked_initial = 0
    checked_fixes = 0
    for sc in scenarios:
        for rel, content in sc.files.items():
            if rel == "test_rubric.py":
                continue
            checked_initial += 1
            assert validate_code_hygiene(rel, content, is_new_file=True) == [], f"{sc.scenario_id}:{rel}"
            assert validate_python_ast_guard(rel, content) == [], f"{sc.scenario_id}:{rel}"
            scoped = f"eval_runs/r2/{sc.scenario_id}/{rel}"
            assert validate_code_hygiene(scoped, content, is_new_file=True) == [], scoped
        for rel, content in sc.reference_fix.items():
            checked_fixes += 1
            assert validate_code_hygiene(rel, content, is_new_file=True) == [], f"{sc.scenario_id}:fix:{rel}"
            assert validate_python_ast_guard(rel, content) == [], f"{sc.scenario_id}:fix:{rel}"
    assert checked_initial >= 7 and checked_fixes >= 7


def test_r2_compare_to_run_id_e2e_and_containment_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_sc, mid_sc = _make_scorecard("base-01", False), _make_scorecard("mid-02", True)
    base_json, _ = ewa.persist_scorecard(base_sc, render_scorecard_markdown(base_sc), data_dir=tmp_path)
    mid_json, _ = ewa.persist_scorecard(mid_sc, render_scorecard_markdown(mid_sc), data_dir=tmp_path)
    base_snap, mid_snap = Path(base_json).read_text(encoding="utf-8"), Path(mid_json).read_text(encoding="utf-8")

    ok_runner = lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")
    monkeypatch.setattr(ewa, "run_silent", ok_runner)

    assert suite_cli.main(["eval-run", "--mode", "prompt-pack", "--scenarios", "ground_truth_guess", "--run-id", "r2-pack", "--data-dir", str(tmp_path), "--json"]) == 0
    pack = json.loads(capsys.readouterr().out)
    assert suite_cli.main(["eval-score", "--run-dir", pack["run_dir"], "--run-id", "r2-score", "--compare-to", "base-01", "--data-dir", str(tmp_path), "--json"]) == 0
    scored = json.loads(capsys.readouterr().out)
    assert scored["ok"] is True and scored["scorecard"]["comparison"]["previous_run_id"] == "base-01"
    assert scored["scorecard"]["comparison"]["delta_pass_at_1"] == pytest.approx(1.0)

    assert suite_cli.main(["eval-run", "--mode", "command", "--agent-cmd", "fake-agent {scenario_dir}", "--scenarios", "ground_truth_guess", "--run-id", "r2-cmd", "--compare-to", "base-01", "--data-dir", str(tmp_path), "--json"]) == 0
    cmd_out = json.loads(capsys.readouterr().out)
    assert cmd_out["ok"] is True and cmd_out["scorecard"]["comparison"]["previous_run_id"] == "base-01"
    assert Path(base_json).read_text(encoding="utf-8") == base_snap and Path(mid_json).read_text(encoding="utf-8") == mid_snap

    (tmp_path / "fora.json").write_text(json.dumps(base_sc), encoding="utf-8")
    (tmp_path / "eval_scorecards" / "corrupt-01.json").write_text(
        json.dumps({"run_id": "corrupt-01", "pass_at_1": None, "regression_rate": 0.0, "results": None}),
        encoding="utf-8",
    )
    for bad_ref in ("inexistente-99", "../fora", "corrupt-01"):
        rc = suite_cli.main(["eval-score", "--run-dir", pack["run_dir"], "--compare-to", bad_ref, "--data-dir", str(tmp_path), "--json"])
        err_payload = json.loads(capsys.readouterr().out)
        assert rc == 1 and err_payload["ok"] is False and isinstance(err_payload["error"], str) and err_payload["error"]


def test_r2_scoring_rejects_non_finite_bool_negative_and_allow_nan_false(tmp_path: Path) -> None:
    valid_res = [{"scenario_id": "s1", "bug_pattern": "ground_truth_guess", "passed": True, "duration_ms": 2.0}]
    for bad_dur in (float("nan"), float("inf"), float("-inf"), -0.1, None, True, False):
        with pytest.raises(ValueError):
            compute_scorecard("run-dur", [{**valid_res[0], "duration_ms": bad_dur}])

    good_prev = {"run_id": "p0", "pass_at_1": 0.5, "regression_rate": 0.5, "results": [{"scenario_id": "s1", "passed": True}]}
    for field in ("pass_at_1", "regression_rate"):
        for bad_val in (float("nan"), float("inf"), float("-inf"), -0.1, None, True):
            with pytest.raises(ValueError):
                compute_scorecard("run-prev", valid_res, previous={**good_prev, field: bad_val})
    for bad_results in (None, "not-list", {}, ["not-dict"], [{"scenario_id": "s1"}]):
        with pytest.raises(ValueError):
            compute_scorecard("run-prev", valid_res, previous={**good_prev, "results": bad_results})

    with pytest.raises(ValueError):
        ewa.persist_scorecard({"run_id": "nan-01", "pass_at_1": float("nan")}, "# md\n", data_dir=tmp_path)
    assert not (tmp_path / "eval_scorecards" / "nan-01.json").exists()


def test_r2_cli_empty_scenarios_filter_is_fail_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for bad_arg in ("", " , "):
        rc = suite_cli.main(["eval-run", "--mode", "prompt-pack", "--scenarios", bad_arg, "--data-dir", str(tmp_path), "--json"])
        payload = json.loads(capsys.readouterr().out)
        assert rc == 1 and payload["ok"] is False and "scenarios" in payload["error"].lower()
    runs_dir = tmp_path / "eval_runs"
    assert not runs_dir.exists() or list(runs_dir.iterdir()) == []


def test_r2_hardening_rubric_streams_manifest_pattern_and_fanout(tmp_path: Path) -> None:
    dual_runner = lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, stdout="STDOUT_FAIL_DETAIL", stderr="STDERR_TRACE_DETAIL")
    passed, rc, duration_ms, err = ewa.execute_scenario_rubric(tmp_path, runner=dual_runner)
    assert passed is False and rc == 1 and duration_ms >= 0.0
    assert "STDOUT_FAIL_DETAIL" in err and "STDERR_TRACE_DETAIL" in err

    for idx, bad_pat in enumerate(("ground_truth\nguess", "ground_truth\u2028guess")):
        rdir = tmp_path / f"run-{idx}"
        sdir = rdir / "s1"
        sdir.mkdir(parents=True)
        manifest = {"run_id": f"run-{idx}", "scenarios": [{"scenario_id": "s1", "bug_pattern": bad_pat, "scenario_dir": str(sdir)}]}
        (rdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(ValueError):
            ewa.load_eval_manifest(rdir)

    wf_dir = tmp_path / "wf with space"
    ok_sdir = wf_dir / "s1"
    ok_sdir.mkdir(parents=True)
    missing_entry = [{"scenario_id": "s-miss", "bug_pattern": "silent_fallback", "scenario_dir": str(wf_dir / "missing"), "prompt": "Fix"}]
    with pytest.raises(ValueError, match="não existe"):
        _exec_eval_fanout({"run_dir": str(wf_dir), "scenarios": missing_entry})

    ok_entry = [{"scenario_id": "s1", "bug_pattern": "silent_fallback", "scenario_dir": str(ok_sdir), "prompt": "Fix"}]
    ns = _exec_eval_fanout({"run_dir": str(wf_dir), "scenarios": ok_entry})
    assert ns["result"]["score_command"] == f'bin/suite-cli eval-score --run-dir "{wf_dir}" --json'

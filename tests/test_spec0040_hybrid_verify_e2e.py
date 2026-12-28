"""Testes E2E in-process de monorepo híbrido Python+TS no pipeline execute_full_workspace_verification (Spec 0040)."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from suite.adapters import mutation_batch_adapter as mba
from suite.adapters import verification_state_adapter as vsa
from suite.adapters.mutation_batch_adapter import run_parallel_mutation_batch
from suite.adapters.verification_state_adapter import execute_full_workspace_verification
from suite.policies.mutation_scope_policy import build_test_reference_index

_ASAAS_POLICY_TS = (
    "// Role: policy\n"
    "export function isValidPayment(amount: number, paid: boolean): boolean {\n"
    "  if (amount > 0 && paid === true) {\n"
    "    return true;\n"
    "  }\n"
    "  return false;\n"
    "}\n"
)

_ASAAS_SERVICE_TS = (
    "// Role: service\n"
    "export function computeFee(amount: number): number {\n"
    "  return amount > 100 ? amount - 5 : amount + 1;\n"
    "}\n"
)

_ASAAS_TEST_TS = (
    "import { describe, expect, it } from 'vitest';\n"
    "import { isValidPayment } from '../src/asaas_policy';\n"
    "describe('asaas_policy', () => {\n"
    "  it('accepts paid positive amount', () => {\n"
    "    expect(isValidPayment(10, true)).toBe(true);\n"
    "  });\n"
    "});\n"
)

_PY_POLICY = (
    "# Role: policy\n"
    "def compute_total(value: int) -> int:\n"
    "    if value > 0:\n"
    "        return value + 10\n"
    "    return 0\n"
)

_PY_TEST = (
    "from src.py_policy import compute_total\n"
    "def test_compute_total() -> None:\n"
    "    assert compute_total(5) == 15\n"
    "    assert compute_total(0) == 0\n"
)


def _proc(rc: int = 0, stdout: str = "1 passed", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def _write_lcov(subproj_root: Path, sf_path: str, line_hits: dict[int, int]) -> Path:
    cov_dir = subproj_root / "coverage"
    cov_dir.mkdir(parents=True, exist_ok=True)
    lines = ["TN:", f"SF:{sf_path}"]
    for ln, hits in sorted(line_hits.items()):
        lines.append(f"DA:{ln},{hits}")
    lines.append("end_of_record")
    lcov_path = cov_dir / "lcov.info"
    lcov_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return lcov_path


def _seed_hybrid_monorepo(tmp_path: Path, name: str) -> tuple[Path, Path, Path, Path]:
    ws = tmp_path / name
    (ws / "src").mkdir(parents=True, exist_ok=True)
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "tools").mkdir(parents=True, exist_ok=True)
    (ws / "pyproject.toml").write_text('[project]\nname = "hybrid"\n', encoding="utf-8")
    (ws / "tools" / "dev.py").write_text('print("1 passed")\n', encoding="utf-8")
    py_prod = ws / "src" / "py_policy.py"
    py_prod.write_text(_PY_POLICY, encoding="utf-8")
    (ws / "tests" / "test_py_policy.py").write_text(_PY_TEST, encoding="utf-8")

    api_root = ws / "cloud" / "api"
    (api_root / "src").mkdir(parents=True, exist_ok=True)
    (api_root / "tests").mkdir(parents=True, exist_ok=True)
    (api_root / "package.json").write_text(
        json.dumps(
            {
                "name": "cloud-api",
                "scripts": {"test": "vitest run"},
                "devDependencies": {"vitest": "^2.0.0", "typescript": "^5.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (api_root / "tsconfig.json").write_text('{"compilerOptions": {"strict": true, "noEmit": true}}\n', encoding="utf-8")
    ts_prod = api_root / "src" / "asaas_policy.ts"
    ts_prod.write_text(_ASAAS_POLICY_TS, encoding="utf-8")
    (api_root / "tests" / "asaas_policy.test.ts").write_text(_ASAAS_TEST_TS, encoding="utf-8")
    return ws, py_prod, ts_prod, api_root


def test_c0040_01_verify_propagates_touched_files_to_static_checks_in_hybrid_monorepo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, py_prod, ts_prod, api_root = _seed_hybrid_monorepo(tmp_path, "hybrid_static")
    touched = ["src/py_policy.py", "cloud/api/src/asaas_policy.ts"]
    seen_static: dict[str, Any] = {}

    def _capture_static(
        ws_root: Path,
        stack_id: str,
        *,
        runner: Any = None,
        timeout_sec: float | None = None,
        touched_files: list[str] | None = None,
    ) -> dict[str, Any]:
        seen_static["ws_root"] = Path(ws_root).resolve()
        seen_static["stack_id"] = stack_id
        seen_static["touched_files"] = list(touched_files or [])
        return {"ok": True, "checks": [], "error": ""}

    def _fake_runner(argv: list[str], cwd: Path | str | None = None, **_kw: Any) -> SimpleNamespace:
        cmd_str = " ".join(str(tok) for tok in argv).lower()
        if "vitest" in cmd_str and Path(cwd or "").resolve() == api_root.resolve():
            return _proc(1, "FAIL mutant killed", "")
        if "-m pytest" in cmd_str:
            return _proc(1, "1 failed", "")
        return _proc(0, "1 passed", "")

    monkeypatch.setattr(vsa, "run_repo_static_checks", _capture_static)
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "smoke", "error": ""})
    monkeypatch.setattr(vsa, "run_silent", _fake_runner)

    res = execute_full_workspace_verification(str(ws), touched, [])
    assert res["error"] == ""
    assert res["ok"] is True
    assert seen_static["ws_root"] == ws.resolve()
    assert seen_static["stack_id"] == "python"
    assert seen_static["touched_files"] == touched
    assert py_prod.read_text(encoding="utf-8") == _PY_POLICY
    assert ts_prod.read_text(encoding="utf-8") == _ASAAS_POLICY_TS


def test_c0040_01_verify_runs_subproject_tsc_and_blocks_on_ts_type_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, _, _, api_root = _seed_hybrid_monorepo(tmp_path, "hybrid_tsc_fail")
    local_bin = api_root / "node_modules" / ".bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    tsc_bin = local_bin / ("tsc.cmd" if sys.platform == "win32" else "tsc")
    tsc_bin.write_text("@echo off\n", encoding="utf-8")

    invoked_cmds: list[tuple[list[str], Path]] = []

    def _fake_run_silent(argv: list[str], cwd: Path | str | None = None, **_kw: Any) -> SimpleNamespace:
        cwd_path = Path(cwd).resolve() if cwd is not None else ws.resolve()
        invoked_cmds.append(([str(x) for x in argv], cwd_path))
        if any("tsc" in str(tok).lower() for tok in argv):
            return _proc(2, "", "src/asaas_policy.ts(3,7): error TS2322: Type mismatch")
        return _proc(0, "1 passed", "")

    monkeypatch.setattr(vsa, "run_silent", _fake_run_silent)
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "smoke", "error": ""})

    res = execute_full_workspace_verification(str(ws), ["cloud/api/src/asaas_policy.ts"], [])
    assert res["ok"] is False
    assert res["static_passed"] is False
    assert "cloud/api:tsc --noEmit" in res["error"]
    assert any(
        cwd_path == api_root.resolve() and "--noEmit" in cmd and any("tsc" in tok.lower() for tok in cmd)
        for cmd, cwd_path in invoked_cmds
    )


def test_c0040_02_parallel_mutation_batch_runs_ts_ast_mutation_and_fails_on_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, py_prod, ts_prod, api_root = _seed_hybrid_monorepo(tmp_path, "hybrid_mut")
    ts_service = api_root / "src" / "asaas_service.ts"
    ts_service.write_text(_ASAAS_SERVICE_TS, encoding="utf-8")
    ts_no_role = api_root / "src" / "notes.ts"
    ts_no_role.write_text("export const VALUE = 1 + 2;\n", encoding="utf-8")

    py_test_path = ws / "tests" / "test_py_policy.py"
    ts_test_path = api_root / "tests" / "asaas_policy.test.ts"
    rel_to_path = {
        "tests/test_py_policy.py": py_test_path,
        "cloud/api/tests/asaas_policy.test.ts": ts_test_path,
    }
    rel_test_sources = {
        "tests/test_py_policy.py": _PY_TEST,
        "cloud/api/tests/asaas_policy.test.ts": _ASAAS_TEST_TS,
    }
    ordered_py = ["tests/test_py_policy.py"]
    ref_idx = build_test_reference_index({"tests/test_py_policy.py": _PY_TEST})
    diff_cf = {"cloud/api/src/asaas_policy.ts": {3}, "src/py_policy.py": {3}}

    # 1. Runner falha ao detectar mutação no disco -> mata mutantes TS e restaura arquivo original
    seen_commands: list[tuple[list[str], Path]] = []
    observed_mutated_snapshots: list[str] = []

    def _killing_ts_runner(argv: list[str], cwd: Path | str | None = None, **_kw: Any) -> SimpleNamespace:
        seen_commands.append(([str(t) for t in argv], Path(cwd or "").resolve()))
        current_text = ts_prod.read_text(encoding="utf-8")
        observed_mutated_snapshots.append(current_text)
        assert current_text != _ASAAS_POLICY_TS
        return _proc(1, "FAIL tests/asaas_policy.test.ts", "")

    ok_batch = run_parallel_mutation_batch(
        ws,
        [str(ts_no_role), str(ts_test_path), str(ts_service), str(ts_prod)],
        rel_to_path,
        rel_test_sources,
        ordered_py,
        ref_idx,
        diff_cf,
        effective_py=sys.executable,
        max_auto_mutants=4,
        ts_runner=_killing_ts_runner,
    )
    assert ok_batch["ok"] is True
    assert ok_batch["fatal_error"] is None
    assert ok_batch["mutants_tested"] >= 2
    assert ok_batch["mutants_killed"] == ok_batch["mutants_tested"]
    assert ok_batch["mutants_survived"] == 0
    assert ts_prod.read_text(encoding="utf-8") == _ASAAS_POLICY_TS
    assert list(ts_prod.parent.glob(".suite_ts_mut_*")) == []
    assert seen_commands[0][1] == api_root.resolve()
    assert seen_commands[0][0] == ["npx", "vitest", "run", "tests/asaas_policy.test.ts"]

    # 2. Runner retorna 0 (teste fraco) -> mutante TS sobrevive e reprova batch
    surv_batch = run_parallel_mutation_batch(
        ws,
        [str(ts_prod)],
        rel_to_path,
        rel_test_sources,
        ordered_py,
        ref_idx,
        diff_cf,
        effective_py=sys.executable,
        max_auto_mutants=2,
        ts_runner=lambda *_a, **_kw: _proc(0, "1 passed", ""),
    )
    assert surv_batch["ok"] is False
    assert surv_batch["fatal_error"] is None
    assert surv_batch["mutants_survived"] == 2
    assert all(item["file"] == "asaas_policy.ts" for item in surv_batch["details"])
    assert ts_prod.read_text(encoding="utf-8") == _ASAAS_POLICY_TS

    # 3. Paralelismo híbrido Python + TS respeita orçamento e ordem determinística, incluindo service com diff_lines
    ts_calls: list[tuple[str, set[int] | None, list[str] | None]] = []

    def _fake_py_trial(target: str, _cmd: str, **_kw: Any) -> dict[str, Any]:
        return {"success": False, "mutants_tested": 1, "killed": 0, "survived": [{"line": 3, "description": "py-surv"}]}

    def _fake_ts_trial(
        target: str, _ws: str | Path, diff_lines: set[int] | None = None, **kw: Any
    ) -> dict[str, Any]:
        ts_calls.append((Path(target).name, diff_lines, kw.get("test_command")))
        return {"success": False, "mutants_tested": 1, "killed": 0, "survived": [{"line": 3, "description": f"ts-{Path(target).stem}"}]}

    hybrid_diff_cf = {
        "src/py_policy.py": {3},
        "cloud/api/src/asaas_policy.ts": {3},
        "cloud/api/src/asaas_service.ts": {3},
    }
    monkeypatch.setattr(mba, "run_isolated_ts_mutation_trial", _fake_ts_trial)
    mixed = run_parallel_mutation_batch(
        ws,
        [str(py_prod), str(ts_prod), str(ts_service)],
        rel_to_path,
        rel_test_sources,
        ordered_py,
        ref_idx,
        hybrid_diff_cf,
        effective_py=sys.executable,
        trial_fn=_fake_py_trial,
        total_workers=6,
    )
    assert mixed["ok"] is False
    assert mixed["file_workers"] == 3 and mixed["per_file_workers"] == 2
    assert [(d["file"], d["description"]) for d in mixed["details"]] == [
        ("py_policy.py", "py-surv"),
        ("asaas_policy.ts", "ts-asaas_policy"),
        ("asaas_service.ts", "ts-asaas_service"),
    ]
    assert {name for name, _, _ in ts_calls} == {"asaas_policy.ts", "asaas_service.ts"}


def test_c0040_03_hybrid_verify_combines_python_and_ts_diff_coverage_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, _, ts_prod, api_root = _seed_hybrid_monorepo(tmp_path, "hybrid_cov")
    touched = ["src/py_policy.py", "cloud/api/src/asaas_policy.ts"]
    diff_map = {
        "src/py_policy.py": {3, 4},
        "cloud/api/src/asaas_policy.ts": {2, 3, 4, 6},
    }

    def _fake_run_silent(argv: list[str], cwd: Path | str | None = None, **_kw: Any) -> SimpleNamespace:
        cmd_str = " ".join(str(x) for x in argv).lower()
        if "vitest" in cmd_str or "npm" in cmd_str:
            return _proc(1, "FAIL mutant killed", "")
        return _proc(0, "1 passed", "")

    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "checks": [], "error": ""})
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "smoke", "error": ""})
    monkeypatch.setattr(vsa, "run_silent", _fake_run_silent)

    with monkeypatch.context() as mc:
        mc.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *_a, **_kw: dict(diff_map))
        mc.setattr(
            vsa,
            "measure_python_diff_coverage",
            lambda *_a, **_kw: {
                "ok": True,
                "available": True,
                "ratio": 1.0,
                "min_ratio": 0.80,
                "covered_lines": 2,
                "total_lines": 2,
                "uncovered_by_file": {},
            },
        )
        mc.setattr(
            vsa,
            "execute_mutation_trial",
            lambda *_a, **_kw: {"success": True, "mutants_tested": 1, "killed": 1, "survived": []},
        )

        # 1. Python 100% + TS 25% (1/4 linhas) -> reprova fail-closed
        _write_lcov(api_root, "src/asaas_policy.ts", {2: 1, 3: 0, 4: 0, 6: 0})
        fail_res = execute_full_workspace_verification(str(ws), touched, [])
        assert fail_res["ok"] is False
        assert "Diff-coverage insuficiente" in fail_res["error"]
        assert fail_res["diff_coverage"]["ok"] is False
        assert fail_res["diff_coverage"]["available"] is True
        assert fail_res["diff_coverage"]["uncovered_by_file"] == {"cloud/api/src/asaas_policy.ts": [3, 4, 6]}
        assert ts_prod.read_text(encoding="utf-8") == _ASAAS_POLICY_TS

        # 2. Python 100% + TS 100% (4/4 linhas) -> aprova com totais combinados
        _write_lcov(api_root, "src/asaas_policy.ts", {2: 2, 3: 2, 4: 1, 6: 1})
        pass_res = execute_full_workspace_verification(str(ws), touched, [])
        assert pass_res["ok"] is True
        assert pass_res["diff_coverage"]["ok"] is True
        assert pass_res["diff_coverage"]["available"] is True
        assert pass_res["diff_coverage"]["covered_lines"] == 6
        assert pass_res["diff_coverage"]["total_lines"] == 6
        assert pass_res["diff_coverage"]["ratio"] == 1.0


def test_c0040_03_pure_node_verify_evaluates_ts_diff_coverage_and_ts_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "pure_ts_repo"
    (ws / "src").mkdir(parents=True, exist_ok=True)
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "package.json").write_text(
        json.dumps({"name": "pure-ts", "scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "^2.0.0"}}),
        encoding="utf-8",
    )
    (ws / "tsconfig.json").write_text('{"compilerOptions": {"noEmit": true}}\n', encoding="utf-8")
    ts_prod = ws / "src" / "asaas_policy.ts"
    ts_prod.write_text(_ASAAS_POLICY_TS, encoding="utf-8")
    (ws / "tests" / "asaas_policy.test.ts").write_text(_ASAAS_TEST_TS, encoding="utf-8")

    def _fake_node_runner(argv: list[str], **_kw: Any) -> SimpleNamespace:
        if any("vitest" in str(t).lower() for t in argv):
            return _proc(1, "FAIL mutant killed", "")
        return _proc(0, "1 passed", "")

    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "checks": [], "error": ""})
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "smoke", "error": ""})
    monkeypatch.setattr(vsa, "run_silent", _fake_node_runner)

    with monkeypatch.context() as mc:
        mc.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *_a, **_kw: {"src/asaas_policy.ts": {2, 3, 4, 6}})

        _write_lcov(ws, "src/asaas_policy.ts", {2: 1, 3: 0, 4: 0, 6: 0})
        fail_res = execute_full_workspace_verification(str(ws), ["src/asaas_policy.ts"], [])
        assert fail_res["ok"] is False
        assert "Diff-coverage insuficiente" in fail_res["error"]
        assert fail_res["diff_coverage"]["ratio"] == 0.25

        _write_lcov(ws, "src/asaas_policy.ts", {2: 1, 3: 1, 4: 1, 6: 1})
        ok_res = execute_full_workspace_verification(str(ws), ["src/asaas_policy.ts"], [])
        assert ok_res["ok"] is True
        assert ok_res["diff_coverage"]["ok"] is True
        assert ok_res["diff_coverage"]["ratio"] == 1.0
        assert ts_prod.read_text(encoding="utf-8") == _ASAAS_POLICY_TS


def test_mutation_batch_accepts_kwarg_and_script_only_ts_runner(tmp_path: Path) -> None:
    """Valida inspeção de kwargs e detecção de vitest/jest apenas via scripts.test sem devDependencies."""
    assert mba._accepts_kwarg(lambda a: a, "a") is True
    assert mba._accepts_kwarg(lambda a: a, "missing") is False
    assert mba._accepts_kwarg(lambda a, **kw: a, "missing") is True
    assert mba._accepts_kwarg(lambda: 1, "missing") is False

    vitest_pkg = tmp_path / "pkg_vitest"
    vitest_pkg.mkdir()
    (vitest_pkg / "package.json").write_text(json.dumps({"scripts": {"test": "vitest run"}}), encoding="utf-8")
    assert mba._build_ts_job_command(vitest_pkg, ["tests/a.test.ts"], "") == ["npx", "vitest", "run", "tests/a.test.ts"]

    jest_pkg = tmp_path / "pkg_jest"
    jest_pkg.mkdir()
    (jest_pkg / "package.json").write_text(json.dumps({"scripts": {"test": "jest --ci"}}), encoding="utf-8")
    assert mba._build_ts_job_command(jest_pkg, ["tests/b.test.ts"], "") == ["npx", "jest", "--runInBand", "tests/b.test.ts"]


def test_c0040_02_ts_parallel_mutation_serializes_same_subproject_and_deduplicates_paths(tmp_path: Path) -> None:
    """Prova 0 overlap/contaminação cruzada no mesmo subproj_root e deduplicação de caminhos equivalentes."""
    ws, _, _, api_root = _seed_hybrid_monorepo(tmp_path, "hybrid_ts_lock")
    a_src = "// Role: policy\nexport function isPositive(x: number): boolean {\n  return x > 0;\n}\n"
    b_src = "// Role: policy\nexport function isAllowed(flag: boolean): boolean {\n  return flag === true;\n}\n"
    a_file, b_file = api_root / "src" / "a_policy.ts", api_root / "src" / "b_policy.ts"
    a_file.write_text(a_src, encoding="utf-8")
    b_file.write_text(b_src, encoding="utf-8")
    a_test_src = "import { isPositive } from '../src/a_policy';\nexport const aOk = isPositive(1);\n"
    b_test_src = "import { isAllowed } from '../src/b_policy';\nexport const bOk = isAllowed(true);\n"
    a_test, b_test = api_root / "tests" / "a_policy.test.ts", api_root / "tests" / "b_policy.test.ts"
    a_test.write_text(a_test_src, encoding="utf-8")
    b_test.write_text(b_test_src, encoding="utf-8")

    rel_to_path = {"cloud/api/tests/a_policy.test.ts": a_test, "cloud/api/tests/b_policy.test.ts": b_test}
    rel_test_sources = {"cloud/api/tests/a_policy.test.ts": a_test_src, "cloud/api/tests/b_policy.test.ts": b_test_src}
    ref_idx, diff_cf = build_test_reference_index({}), {"cloud/api/src/a_policy.ts": {3}, "cloud/api/src/b_policy.ts": {3}}
    state_lock, pause = threading.Lock(), threading.Event()
    active_in_subproj, max_concurrent = 0, 0
    observed_states: list[tuple[bool, bool]] = []
    drifts: list[tuple[str, str]] = []

    def _concurrent_ts_runner(argv: list[str], cwd: Path | str | None = None, **_kw: Any) -> SimpleNamespace:
        nonlocal active_in_subproj, max_concurrent
        assert Path(cwd or "").resolve() == api_root.resolve()
        with state_lock:
            active_in_subproj += 1
            max_concurrent = max(max_concurrent, active_in_subproj)
            a_before, b_before = a_file.read_text(encoding="utf-8"), b_file.read_text(encoding="utf-8")
            observed_states.append((a_before != a_src, b_before != b_src))
        pause.wait(0.025)
        a_after, b_after = a_file.read_text(encoding="utf-8"), b_file.read_text(encoding="utf-8")
        with state_lock:
            if a_after != a_before or b_after != b_before:
                drifts.append((a_after, b_after))
            active_in_subproj -= 1
        return _proc(1, f"FAIL {' '.join(str(x) for x in argv)}", "")

    batch_res = run_parallel_mutation_batch(
        ws, ["cloud/api/src/a_policy.ts", "cloud/api/src/b_policy.ts"], rel_to_path, rel_test_sources, [], ref_idx, diff_cf,
        effective_py=sys.executable, max_auto_mutants=2, ts_runner=_concurrent_ts_runner, total_workers=4,
    )
    assert batch_res["ok"] is True and batch_res["fatal_error"] is None
    assert batch_res["file_workers"] == 2 and batch_res["mutants_tested"] == 3 and batch_res["mutants_killed"] == 3
    assert max_concurrent == 1 and drifts == []
    assert any(a_m and not b_m for a_m, b_m in observed_states)
    assert any(b_m and not a_m for a_m, b_m in observed_states)
    assert all(a_m != b_m for a_m, b_m in observed_states)
    assert a_file.read_text(encoding="utf-8") == a_src and b_file.read_text(encoding="utf-8") == b_src
    assert list((api_root / "src").glob(".suite_ts_mut_*")) == []

    dedup_calls: list[list[str]] = []

    def _dedup_ts_runner(argv: list[str], **_kw: Any) -> SimpleNamespace:
        dedup_calls.append([str(tok) for tok in argv])
        assert a_file.read_text(encoding="utf-8") != a_src
        return _proc(1, "FAIL mutant killed", "")

    dedup_res = run_parallel_mutation_batch(
        ws, ["cloud/api/src/a_policy.ts", "./cloud/api/src/a_policy.ts"], rel_to_path, rel_test_sources, [], ref_idx, diff_cf,
        effective_py=sys.executable, max_auto_mutants=2, ts_runner=_dedup_ts_runner, total_workers=4,
    )
    assert dedup_res["ok"] is True and dedup_res["fatal_error"] is None
    assert dedup_res["file_workers"] == 1 and dedup_res["mutants_tested"] == 1 and dedup_res["mutants_killed"] == 1
    assert len(dedup_calls) == 1 and a_file.read_text(encoding="utf-8") == a_src

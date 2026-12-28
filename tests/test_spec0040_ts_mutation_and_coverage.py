"""Testes da Spec 0040 (crit-0040-02 e crit-0040-03): mutação AST TypeScript/JS e diff-coverage LCOV/V8."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from suite.adapters.ts_diff_coverage_adapter import (
    _is_safe_regular_artifact,
    _is_symlink_or_reparse,
    combine_diff_coverage_results as adapter_combine_diff_coverage,
    measure_ts_diff_coverage,
)
from suite.adapters.ts_mutation_adapter import (
    extract_ts_mutation_candidates,
    find_nearest_ts_subproject_root,
    run_isolated_ts_mutation_trial,
)
from suite.policies.ts_coverage_policy import (
    combine_diff_coverage_results,
    evaluate_ts_diff_coverage,
    parse_istanbul_v8_json,
    parse_lcov_records,
)
from suite.policies.ts_mutation_policy import (
    TS_CODE_SUFFIXES,
    TS_MUTATION_ROLE_RE,
    apply_byte_span_mutation,
    find_ts_referencing_tests,
    has_mutable_ts_role,
    is_pure_ts_role,
    select_ts_mutation_candidates,
)

SAMPLE_TS = """// Role: policy
import { helper } from './helper';
export type Mode = true | false;
export interface Config {
  enabled: boolean;
}
// a === b && true
export function evaluateScore(a: number, b: number, ready: boolean): boolean {
  const sum: number = a + b;
  const prod = a * b;
  const label = 'a === b && true';
  const casted = a as true;
  const nonNull = label!;
  if (a === b && ready !== false || a < b && a <= 10 && b > 0 && b >= 1 && a == b && a != 2) {
    return !ready ? true : false;
  }
  return sum - prod / 2 > 0 && Boolean(casted) && nonNull.length > 0;
}
"""


def test_ts_mutation_policy_roles_selection_and_byte_span() -> None:
    assert TS_CODE_SUFFIXES == frozenset({".ts", ".tsx", ".js", ".jsx"})
    assert TS_MUTATION_ROLE_RE.search("// Role: policy\nexport const x = 1;") is not None
    assert TS_MUTATION_ROLE_RE.search("/* Role: adapter */\nexport const x = 1;") is not None
    assert has_mutable_ts_role("// Role: service\nexport const x = 1;") is True
    assert is_pure_ts_role("// Role: value\nexport const x = 1;") is True
    assert is_pure_ts_role("// Role: adapter\nexport const x = 1;") is False
    assert has_mutable_ts_role("// Role: port\nexport interface P {}") is False
    assert has_mutable_ts_role("\n\n\n\n\n// Role: policy\n") is False

    raw_cands = [
        {"line": 12, "start_byte": 90, "end_byte": 93, "replacement": "!=="},
        {"line": 8, "start_byte": 40, "end_byte": 42, "replacement": "||"},
        {"line": 8, "start_byte": 20, "end_byte": 23, "replacement": "!=="},
        {"line": 8, "start_byte": 20, "end_byte": 23, "replacement": "!=="},
        {"line": 15, "start_byte": 120, "end_byte": 121, "replacement": "-"},
    ]
    picked = select_ts_mutation_candidates(raw_cands, diff_lines={8, 12}, max_mutants=2)
    assert [(c["line"], c["start_byte"]) for c in picked] == [(8, 20), (8, 40)]
    assert select_ts_mutation_candidates(raw_cands, diff_lines=set(), max_mutants=4) == []
    assert select_ts_mutation_candidates(raw_cands, diff_lines=None, max_mutants=0) == []

    original = "const ok = a === b; // café".encode("utf-8")
    idx = original.index(b"===")
    mutated = apply_byte_span_mutation(original, idx, idx + 3, b"!==")
    assert mutated == "const ok = a !== b; // café".encode("utf-8")

    with pytest.raises(ValueError):
        apply_byte_span_mutation(original, -1, 2, b"x")
    with pytest.raises(ValueError):
        apply_byte_span_mutation(original, 5, 5, b"x")
    with pytest.raises(ValueError):
        apply_byte_span_mutation(original, 5, len(original) + 1, b"x")
    with pytest.raises(ValueError):
        apply_byte_span_mutation(original, True, 3, b"x")
    with pytest.raises(TypeError):
        apply_byte_span_mutation("not-bytes", 0, 1, b"x")  # type: ignore[arg-type] -- valida erro de tipo em runtime
    with pytest.raises(TypeError):
        apply_byte_span_mutation(original, 0, 1, "not-bytes")  # type: ignore[arg-type] -- valida erro de tipo em runtime


def test_find_ts_referencing_tests_matches_imports_and_stems() -> None:
    tests = {
        "tests/score.test.ts": "import { evaluateScore } from '../src/score';\nexpect(evaluateScore(1, 2, true)).toBe(true);",
        "tests/other.spec.ts": "// score mencionado só em comentário\nimport { foo } from '../src/other';",
        "tests/ui.test.tsx": "import { render } from '@testing-library/react';\nimport { score } from '../src/score.ts';",
        "tests/score_test.py": "import score\nassert True",
    }
    matched = find_ts_referencing_tests("src/score.ts", tests)
    assert matched == ["tests/score.test.ts", "tests/ui.test.tsx"]
    assert find_ts_referencing_tests("src/auth/index.ts", {"tests/auth.test.ts": "import { x } from '../src/auth';"}) == ["tests/auth.test.ts"]

    fallback_ref = find_ts_referencing_tests(
        "src/pricing.js",
        {
            "tests/pricing.spec.js": "const fn = pricing;\nexpect(fn(1)).toBe(2);",
            "tests/unrelated.test.js": "expect(1 + 1).toBe(2);",
        },
    )
    assert fallback_ref == ["tests/pricing.spec.js"]
    assert find_ts_referencing_tests("src/missing.ts", tests) == []


def test_extract_ts_mutation_candidates_real_tree_sitter_and_ignores_types_strings_comments() -> None:
    src_bytes = SAMPLE_TS.encode("utf-8")
    cands = extract_ts_mutation_candidates(src_bytes, ".ts")
    pairs = {(c["original"], c["replacement"]) for c in cands}

    expected_pairs = {
        ("+", "-"),
        ("*", "/"),
        ("===", "!=="),
        ("&&", "||"),
        ("!==", "==="),
        ("||", "&&"),
        ("<", "<="),
        ("<=", "<"),
        (">", ">="),
        (">=", ">"),
        ("==", "!="),
        ("!=", "=="),
        ("!", ""),
        ("true", "false"),
        ("false", "true"),
        ("-", "+"),
        ("/", "*"),
    }
    assert expected_pairs.issubset(pairs)

    cand_lines = {c["line"] for c in cands}
    # Linhas 2 (import), 3 (type alias), 4-6 (interface), 7 (comment), 11 (string), 12 (as true), 13 (non-null foo!)
    for ignored_line in (2, 3, 4, 5, 7, 11, 12, 13):
        assert ignored_line not in cand_lines

    tsx_bytes = b"export const Btn = ({ ok }: { ok: boolean }) => <div>{ok === true ? 'yes' : 'no'}</div>;\n"
    tsx_cands = extract_ts_mutation_candidates(tsx_bytes, ".tsx")
    assert any(c["original"] == "===" and c["replacement"] == "!==" for c in tsx_cands)

    js_bytes = b"export function isPositive(n) { return!n || n > 0; }\n"
    js_cands = extract_ts_mutation_candidates(js_bytes, ".js")
    assert any(c["original"] == ">" and c["replacement"] == ">=" for c in js_cands)
    assert any(c["original"] == "!" and c["replacement"] == " " for c in js_cands)
    assert extract_ts_mutation_candidates(b"x = 1", ".py") == []


def test_ts_mutation_trial_kill_survive_and_subproject_cwd(tmp_path: Path) -> None:
    subproj = tmp_path / "cloud" / "api"
    src_dir = subproj / "src"
    test_dir = subproj / "tests"
    src_dir.mkdir(parents=True)
    test_dir.mkdir(parents=True)

    (subproj / "package.json").write_text(
        json.dumps({"name": "api", "devDependencies": {"vitest": "^2.0.0"}, "scripts": {"test": "vitest run"}}),
        encoding="utf-8",
    )
    target = src_dir / "gate.ts"
    orig_code = "// Role: policy\nexport function isAllowed(a: number, b: number): boolean {\n  return a === b && a > 0;\n}\n"
    orig_bytes = orig_code.encode("utf-8")
    target.write_bytes(orig_bytes)
    (test_dir / "gate.test.ts").write_text("import { isAllowed } from '../src/gate';\n", encoding="utf-8")

    assert find_nearest_ts_subproject_root(target, tmp_path) == subproj.resolve()

    observed_cwds: list[Path] = []
    observed_argvs: list[list[str]] = []
    observed_paths: list[str] = []
    seen_mutated_payloads: list[bytes] = []

    def kill_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> SimpleNamespace:
        observed_cwds.append(Path(cwd))
        observed_argvs.append(list(argv))
        observed_paths.append(env["PATH"])
        disk_bytes = target.read_bytes()
        seen_mutated_payloads.append(disk_bytes)
        assert disk_bytes != orig_bytes
        return SimpleNamespace(returncode=1, stdout="1 failed", stderr="")

    res_kill = run_isolated_ts_mutation_trial(target, tmp_path, diff_lines={3}, max_mutants=4, runner=kill_runner)
    assert res_kill["success"] is True
    assert res_kill["error"] == ""
    assert res_kill["mutants_tested"] == 3
    assert res_kill["killed"] == 3
    assert res_kill["survived"] == []
    assert target.read_bytes() == orig_bytes
    assert list(src_dir.glob("*.tmp")) == []
    assert all(c == subproj.resolve() for c in observed_cwds)
    assert observed_argvs[0] == ["npx", "vitest", "run", "tests/gate.test.ts"]
    assert str(subproj.resolve()).lower() not in observed_paths[0].lower()

    def survive_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> SimpleNamespace:
        disk_bytes = target.read_bytes()
        rc = 0 if b"!==" in disk_bytes else 1
        return SimpleNamespace(returncode=rc, stdout="1 passed" if rc == 0 else "1 failed", stderr="")

    res_surv = run_isolated_ts_mutation_trial(target, tmp_path, diff_lines={3}, max_mutants=4, runner=survive_runner)
    assert res_surv["success"] is False
    assert res_surv["mutants_tested"] == 3
    assert res_surv["killed"] == 2
    assert len(res_surv["survived"]) == 1
    assert res_surv["survived"][0] == {"line": 3, "description": "=== -> !=="}
    assert target.read_bytes() == orig_bytes
    assert list(src_dir.glob("*.tmp")) == []


def test_ts_mutation_trial_restores_file_on_exception_and_baseline_fail_closed(tmp_path: Path) -> None:
    target = tmp_path / "calc.ts"
    orig_bytes = b"// Role: policy\nexport const add = (a: number, b: number): number => a + b;\n"
    target.write_bytes(orig_bytes)

    def exploding_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> Any:
        assert target.read_bytes() != orig_bytes
        raise RuntimeError("falha inesperada no runner")

    with pytest.raises(RuntimeError, match="falha inesperada"):
        run_isolated_ts_mutation_trial(target, tmp_path, diff_lines={2}, runner=exploding_runner, test_command=["npm", "test"])
    assert target.read_bytes() == orig_bytes
    assert list(tmp_path.glob("*.tmp")) == []

    def os_err_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> Any:
        assert target.read_bytes() != orig_bytes
        raise OSError("executável indisponível")

    res_os = run_isolated_ts_mutation_trial(target, tmp_path, diff_lines={2}, runner=os_err_runner, test_command=["npm", "test"])
    assert res_os["success"] is False
    assert "Falha ao executar runner TS" in res_os["error"]
    assert target.read_bytes() == orig_bytes

    calls: list[bytes] = []

    def broken_baseline_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> SimpleNamespace:
        calls.append(target.read_bytes())
        return SimpleNamespace(returncode=127, stdout="", stderr="vitest: command not found")

    res_base = run_isolated_ts_mutation_trial(target, tmp_path, diff_lines={2}, runner=broken_baseline_runner, test_command=["npx", "vitest", "run"])
    assert res_base["success"] is False
    assert "Baseline TS falhou" in res_base["error"]
    assert len(calls) == 2
    assert calls[0] != orig_bytes
    assert calls[1] == orig_bytes
    assert target.read_bytes() == orig_bytes


def test_ts_mutation_trial_security_guards_and_decoy_rejection(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside_spec0040.ts"
    outside.write_text("// Role: policy\nexport const x = 1 + 2;\n", encoding="utf-8")
    try:
        res_out = run_isolated_ts_mutation_trial(outside, tmp_path, diff_lines={2})
        assert res_out["success"] is False
        assert "fora do workspace" in res_out["error"]
    finally:
        if outside.exists():
            outside.unlink()

    res_trav = run_isolated_ts_mutation_trial("../escape.ts", tmp_path, diff_lines={1})
    assert res_trav["success"] is False
    assert "traversal" in res_trav["error"].lower()

    py_file = tmp_path / "mod.py"
    py_file.write_text("# Role: policy\nx = 1 + 2\n", encoding="utf-8")
    res_py = run_isolated_ts_mutation_trial(py_file, tmp_path, diff_lines={2})
    assert res_py["success"] is False
    assert "Extensão não suportada" in res_py["error"]

    ts_file = tmp_path / "logic.ts"
    ts_file.write_text("// Role: policy\nexport const f = (a: number, b: number) => a + b;\n", encoding="utf-8")
    decoy_name = "vitest.cmd" if os.name == "nt" else "vitest"
    (tmp_path / decoy_name).write_text("echo evil\n", encoding="utf-8")
    res_decoy = run_isolated_ts_mutation_trial(ts_file, tmp_path, diff_lines={2}, test_command=["vitest", "run"])
    assert res_decoy["success"] is False
    assert "bloqueado" in res_decoy["error"].lower()

    res_meta = run_isolated_ts_mutation_trial(ts_file, tmp_path, diff_lines={2}, test_command=["npm", "test", "&&", "echo"])
    assert res_meta["success"] is False
    assert "shell" in res_meta["error"].lower()

    res_empty = run_isolated_ts_mutation_trial(ts_file, tmp_path, diff_lines={1}, test_command=["npm", "test"])
    assert res_empty == {"success": True, "mutants_tested": 0, "killed": 0, "survived": [], "error": ""}

    res_zero = run_isolated_ts_mutation_trial(
        ts_file,
        tmp_path,
        diff_lines={2},
        test_command=["npx", "vitest", "run"],
        runner=lambda argv, cwd, env, timeout: SimpleNamespace(returncode=0, stdout="No tests found", stderr=""),
    )
    assert res_zero["success"] is False
    assert "zero testes" in res_zero["error"].lower()

    (tmp_path / "package.json").write_text('{"devDependencies":{"jest":"^29.0.0"}}', encoding="utf-8")
    seen_jest_argv: list[list[str]] = []
    res_jest = run_isolated_ts_mutation_trial(
        ts_file,
        tmp_path,
        diff_lines={2},
        runner=lambda argv, cwd, env, timeout: (seen_jest_argv.append(list(argv)) or SimpleNamespace(returncode=1, stdout="1 failed", stderr="")),
    )
    assert res_jest["success"] is True
    assert seen_jest_argv[0][:3] == ["npx", "jest", "--runInBand"]


def test_ts_coverage_policy_lcov_v8_evaluation_and_hybrid_combine() -> None:
    lcov = "\n".join(
        [
            "TN:",
            "SF:src/math.ts",
            "DA:1,2",
            "DA:2,0",
            "DA:bad,line",
            "DA:-5,1",
            "DA:3,5,checksum",
            "end_of_record",
            "DA:99,1",
        ]
    )
    parsed_lcov = parse_lcov_records(lcov)
    assert parsed_lcov == {"src/math.ts": {1: 2, 2: 0, 3: 5}}

    istanbul_json = json.dumps(
        {
            "src/auth.ts": {
                "statementMap": {
                    "0": {"start": {"line": 10, "column": 0}, "end": {"line": 12, "column": 4}},
                    "1": {"start": {"line": 11, "column": 2}, "end": {"line": 11, "column": 20}},
                    "2": {"start": {"line": 15, "column": 0}, "end": {"line": 15, "column": 10}},
                },
                "s": {"0": 0, "1": 4, "2": 1},
            }
        }
    )
    parsed_v8 = parse_istanbul_v8_json(istanbul_json)
    assert parsed_v8 == {"src/auth.ts": {10: 0, 11: 4, 15: 1}}
    assert parse_istanbul_v8_json("{not-json") == {}
    assert parse_istanbul_v8_json("[]") == {}
    assert parse_istanbul_v8_json(json.dumps({"src/l.ts": {"l": {"3": 2, "4": 0}}})) == {"src/l.ts": {3: 2, 4: 0}}
    with pytest.raises(ValueError):
        evaluate_ts_diff_coverage({}, {}, min_ratio=float("nan"))

    cov_eval_fail = evaluate_ts_diff_coverage({"src/auth.ts": {10, 11, 12, 15}}, parsed_v8, min_ratio=0.80)
    assert cov_eval_fail["ok"] is False
    assert cov_eval_fail["available"] is True
    assert cov_eval_fail["covered_lines"] == 2
    assert cov_eval_fail["total_lines"] == 3
    assert cov_eval_fail["ratio"] == pytest.approx(2 / 3)
    assert cov_eval_fail["uncovered_by_file"] == {"src/auth.ts": [10]}

    py_ok = {"ok": True, "available": True, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 10, "total_lines": 10, "uncovered_by_file": {}}
    ts_fail = {"ok": False, "available": True, "ratio": 0.5, "min_ratio": 0.8, "covered_lines": 1, "total_lines": 2, "uncovered_by_file": {"cloud/api/src/a.ts": [7]}}
    combined_masked = combine_diff_coverage_results(py_ok, ts_fail, min_ratio=0.80)
    assert combined_masked["available"] is True
    assert combined_masked["covered_lines"] == 11
    assert combined_masked["total_lines"] == 12
    assert combined_masked["ok"] is False
    assert combined_masked["uncovered_by_file"] == {"cloud/api/src/a.ts": [7]}

    ts_ok = {"ok": True, "available": True, "ratio": 0.8, "min_ratio": 0.8, "covered_lines": 4, "total_lines": 5, "uncovered_by_file": {"cloud/api/src/a.ts": [9]}}
    combined_pass = combine_diff_coverage_results(py_ok, ts_ok, min_ratio=0.80)
    assert combined_pass["ok"] is True
    assert combined_pass["covered_lines"] == 14
    assert combined_pass["total_lines"] == 15
    assert combined_pass["ratio"] == pytest.approx(14 / 15)

    unavail = {"ok": True, "available": False, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 0, "total_lines": 0, "uncovered_by_file": {}}
    assert combine_diff_coverage_results(py_ok, unavail) == py_ok
    assert combine_diff_coverage_results(unavail, ts_ok) == ts_ok
    assert combine_diff_coverage_results(unavail, unavail)["available"] is False
    err_unavail = {"ok": False, "available": False, "ratio": 0.0, "min_ratio": 0.8, "covered_lines": 0, "total_lines": 0, "uncovered_by_file": {}, "error": "runner falhou"}
    assert combine_diff_coverage_results(py_ok, err_unavail)["ok"] is False
    assert combine_diff_coverage_results(err_unavail, ts_ok)["ok"] is False
    assert combine_diff_coverage_results(err_unavail, unavail)["ok"] is False
    assert adapter_combine_diff_coverage is combine_diff_coverage_results


def test_measure_ts_diff_coverage_monorepo_lcov_v8_and_anti_traversal(tmp_path: Path) -> None:
    api_root = tmp_path / "cloud" / "api"
    web_root = tmp_path / "cloud" / "web"
    (api_root / "src").mkdir(parents=True)
    (api_root / "coverage").mkdir(parents=True)
    (web_root / "src").mkdir(parents=True)
    (web_root / "coverage").mkdir(parents=True)
    (api_root / "package.json").write_text('{"name":"api"}', encoding="utf-8")
    (web_root / "package.json").write_text('{"name":"web"}', encoding="utf-8")

    api_file = api_root / "src" / "math.ts"
    web_file = web_root / "src" / "view.tsx"
    api_test = api_root / "src" / "math.test.ts"
    api_file.write_text("export const x = 1;\n", encoding="utf-8")
    web_file.write_text("export const V = () => null;\n", encoding="utf-8")
    api_test.write_text("export const t = 1;\n", encoding="utf-8")

    # Sem artefatos: unavailable gracioso
    (api_root / "coverage").rmdir()
    (web_root / "coverage").rmdir()
    empty_res = measure_ts_diff_coverage(tmp_path, {"cloud/api/src/math.ts": {1, 2}})
    assert empty_res == {"ok": True, "available": False, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 0, "total_lines": 0, "uncovered_by_file": {}}

    (api_root / "coverage").mkdir()
    (web_root / "coverage").mkdir()
    outside_abs = (tmp_path.parent / "secret_outside.ts").resolve()
    (api_root / "coverage" / "lcov.info").write_text(
        "\n".join(
            [
                "SF:src/math.ts",
                "DA:1,3",
                "DA:2,1",
                "DA:3,0",
                "end_of_record",
                "SF:../../secret_outside.ts",
                "DA:1,1",
                "end_of_record",
                f"SF:{outside_abs}",
                "DA:1,1",
                "end_of_record",
            ]
        ),
        encoding="utf-8",
    )
    (web_root / "coverage" / "coverage-final.json").write_text(
        json.dumps(
            {
                str(web_file.resolve()): {
                    "statementMap": {
                        "0": {"start": {"line": 5, "column": 0}, "end": {"line": 5, "column": 10}},
                        "1": {"start": {"line": 6, "column": 0}, "end": {"line": 6, "column": 10}},
                    },
                    "s": {"0": 2, "1": 0},
                }
            }
        ),
        encoding="utf-8",
    )

    diff_map = {
        "cloud/api/src/math.ts": {1, 2, 3},
        "cloud/api/src/math.test.ts": {1, 2, 3},
        "cloud/web/src/view.tsx": {5, 6},
        "../../secret_outside.ts": {1},
    }
    low_res = measure_ts_diff_coverage(tmp_path, diff_map, min_ratio=0.80)
    assert low_res["available"] is True
    assert low_res["covered_lines"] == 3
    assert low_res["total_lines"] == 5
    assert low_res["ratio"] == pytest.approx(0.6)
    assert low_res["ok"] is False
    assert low_res["uncovered_by_file"] == {"cloud/api/src/math.ts": [3], "cloud/web/src/view.tsx": [6]}

    high_res = measure_ts_diff_coverage(tmp_path, {"cloud/api/src/math.ts": {1, 2}, "cloud/web/src/view.tsx": {5}}, min_ratio=0.80)
    assert high_res["available"] is True
    assert high_res["ok"] is True
    assert high_res["ratio"] == pytest.approx(1.0)
    assert high_res["covered_lines"] == 3
    assert high_res["total_lines"] == 3


def test_ts_mutation_span_boundaries_import_precedence_and_artifact_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert apply_byte_span_mutation(b"abc", 0, 3, b"XYZ") == b"XYZ"
    matched = find_ts_referencing_tests(
        "src/math.ts",
        {
            "tests/a.test.ts": "import { add } from './math'; expect(add(1, 2)).toBe(3);",
            "tests/b.test.ts": "const label = 'math'; expect(label).toBe('math');",
        },
    )
    assert matched == ["tests/a.test.ts"]

    cov_dir = tmp_path / "coverage"
    cov_dir.mkdir()
    art = cov_dir / "lcov.info"
    art.write_text("SF:src/a.ts\nDA:1,1\nend_of_record\n", encoding="utf-8")
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == art)
    assert _is_symlink_or_reparse(art) is True
    monkeypatch.setattr(Path, "is_symlink", lambda _self: False)
    monkeypatch.setattr(Path, "resolve", lambda _self, strict=False: (_ for _ in ()).throw(OSError("boom")))
    assert _is_safe_regular_artifact(art, cov_dir, tmp_path) is False

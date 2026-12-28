# Role: adapter
"""Testes das correções de revisão da Spec 0040 (crit-0040-03): semântica Istanbul getLineCoverage e observabilidade."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from suite.adapters import ts_diff_coverage_adapter
from suite.adapters.mutation_batch_adapter import run_parallel_mutation_batch
from suite.adapters.ts_diff_coverage_adapter import measure_ts_diff_coverage
from suite.policies.ts_coverage_policy import (
    evaluate_ts_diff_coverage,
    parse_istanbul_v8_json,
    parse_istanbul_v8_json_with_error,
    parse_lcov_records,
    parse_lcov_records_with_error,
)
from suite.policies.ts_hygiene_policy import (
    audit_ts_test_blocks,
    find_unjustified_ts_suppressions,
    scan_ts_source,
)


def test_istanbul_get_line_coverage_does_not_mask_uncovered_inner_statement() -> None:
    """Bloco if executado (start=2, end=8, hits=1) não pode mascarar statement interno com 0 hits na linha 5."""
    payload = json.dumps(
        {
            "src/branch.ts": {
                "statementMap": {
                    "0": {"start": {"line": 2, "column": 0}, "end": {"line": 8, "column": 1}},
                    "1": {"start": {"line": 5, "column": 4}, "end": {"line": 5, "column": 24}},
                },
                "s": {"0": 1, "1": 0},
            }
        }
    )

    records, err = parse_istanbul_v8_json_with_error(payload)
    assert err == ""
    assert records == {"src/branch.ts": {2: 1, 5: 0}}
    assert parse_istanbul_v8_json(payload) == records

    eval_res = evaluate_ts_diff_coverage({"src/branch.ts": {2, 3, 4, 5, 6, 7, 8}}, records, min_ratio=0.80)
    assert eval_res["available"] is True
    assert eval_res["ok"] is False
    assert eval_res["covered_lines"] == 1
    assert eval_res["total_lines"] == 2
    assert eval_res["ratio"] == pytest.approx(0.5)
    assert eval_res["uncovered_by_file"] == {"src/branch.ts": [5]}


def test_istanbul_same_start_line_takes_max_hits_and_adapter_enforces_ratio(tmp_path: Path) -> None:
    """Múltiplos statements na mesma start.line usam max(hits); measure_ts_diff_coverage reprova ramo interno 0-hit."""
    same_line_payload = json.dumps(
        {
            "src/inline.ts": {
                "statementMap": {
                    "0": {"start": {"line": 4, "column": 0}, "end": {"line": 4, "column": 10}},
                    "1": {"start": {"line": 4, "column": 12}, "end": {"line": 4, "column": 25}},
                    "2": {"start": {"line": 6, "column": 0}, "end": {"line": 6, "column": 15}},
                    "3": {"start": {"line": 6, "column": 17}, "end": {"line": 6, "column": 30}},
                },
                "s": {"0": 0, "1": 3, "2": 2, "3": 0},
            }
        }
    )
    assert parse_istanbul_v8_json(same_line_payload) == {"src/inline.ts": {4: 3, 6: 2}}

    src_dir = tmp_path / "src"
    cov_dir = tmp_path / "coverage"
    src_dir.mkdir()
    cov_dir.mkdir()
    branch_file = src_dir / "branch.ts"
    branch_file.write_text("export function f(x: boolean) {\n  if (x) {\n    return 1;\n  }\n  return 0;\n}\n", encoding="utf-8")
    (cov_dir / "coverage-final.json").write_text(
        json.dumps(
            {
                str(branch_file.resolve()): {
                    "statementMap": {
                        "0": {"start": {"line": 2, "column": 2}, "end": {"line": 8, "column": 3}},
                        "1": {"start": {"line": 5, "column": 4}, "end": {"line": 5, "column": 14}},
                    },
                    "s": {"0": 1, "1": 0},
                }
            }
        ),
        encoding="utf-8",
    )

    res = measure_ts_diff_coverage(tmp_path, {"src/branch.ts": {2, 5}}, min_ratio=0.80)
    assert res["available"] is True
    assert res["ok"] is False
    assert res["covered_lines"] == 1
    assert res["total_lines"] == 2
    assert res["ratio"] == pytest.approx(0.5)
    assert res["uncovered_by_file"] == {"src/branch.ts": [5]}


def test_policy_parsers_with_error_report_explicit_reasons_and_preserve_wrappers() -> None:
    """Parsers *_with_error retornam razão explícita em artefatos inválidos mantendo wrappers retrocompatíveis."""
    rec_broken, err_broken = parse_istanbul_v8_json_with_error("{broken")
    assert rec_broken == {}
    assert err_broken.startswith("json_decode_error:")
    assert parse_istanbul_v8_json("{broken") == {}

    rec_list, err_list = parse_istanbul_v8_json_with_error("[]")
    assert rec_list == {}
    assert err_list == "unexpected_root_type:list"

    rec_schema, err_schema = parse_istanbul_v8_json_with_error(json.dumps({"src/a.ts": {"unknown": 1}}))
    assert rec_schema == {}
    assert err_schema == "istanbul_no_valid_entries"

    rec_bad_stmts, err_bad_stmts = parse_istanbul_v8_json_with_error(
        json.dumps({"src/a.ts": {"statementMap": {"0": "invalid"}, "s": {"0": "invalid"}}})
    )
    assert rec_bad_stmts == {}
    assert err_bad_stmts == "istanbul_no_valid_entries"

    assert parse_istanbul_v8_json_with_error("{}") == ({}, "")
    assert parse_istanbul_v8_json_with_error("   ") == ({}, "")

    rec_lcov_junk, err_lcov_junk = parse_lcov_records_with_error("corrupted payload\nwithout sf or da\n")
    assert rec_lcov_junk == {}
    assert err_lcov_junk == "lcov_no_valid_records"
    assert parse_lcov_records("corrupted payload\nwithout sf or da\n") == {}

    rec_lcov_no_da, err_lcov_no_da = parse_lcov_records_with_error("SF:src/a.ts\nDA:bad,line\nend_of_record\n")
    assert rec_lcov_no_da == {"src/a.ts": {}}
    assert err_lcov_no_da == "lcov_no_valid_da_records"

    assert parse_lcov_records_with_error("") == ({}, "")
    valid_lcov = "SF:src/a.ts\nDA:1,2\nDA:2,0\nend_of_record\n"
    assert parse_lcov_records_with_error(valid_lcov) == ({"src/a.ts": {1: 2, 2: 0}}, "")
    assert parse_lcov_records(valid_lcov) == {"src/a.ts": {1: 2, 2: 0}}


def test_measure_ts_diff_coverage_logs_and_returns_reason_on_corrupted_istanbul_and_lcov(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Artefatos coverage-final.json e lcov.info corrompidos emitem append_diagnostic_log e reason explicativo."""
    src_dir = tmp_path / "src"
    cov_dir = tmp_path / "coverage"
    src_dir.mkdir()
    cov_dir.mkdir()
    (src_dir / "app.ts").write_text("export const v = 1;\n", encoding="utf-8")

    logs: list[tuple[str, str]] = []
    monkeypatch.setattr(ts_diff_coverage_adapter, "append_diagnostic_log", lambda cat, msg: logs.append((cat, msg)))

    istanbul_path = cov_dir / "coverage-final.json"
    istanbul_path.write_text("{broken", encoding="utf-8")
    res_json = measure_ts_diff_coverage(tmp_path, {"src/app.ts": {1}})
    assert res_json["available"] is False
    assert res_json["ok"] is True
    assert "reason" in res_json and "json_decode_error" in res_json["reason"]
    assert any(cat == "ts_diff_coverage" and "json_decode_error" in msg for cat, msg in logs)

    logs.clear()
    istanbul_path.write_text(json.dumps({"src/app.ts": {"not_istanbul": True}}), encoding="utf-8")
    res_schema = measure_ts_diff_coverage(tmp_path, {"src/app.ts": {1}})
    assert res_schema["available"] is False
    assert "reason" in res_schema and "istanbul_no_valid_entries" in res_schema["reason"]
    assert any(cat == "ts_diff_coverage" and "istanbul_no_valid_entries" in msg for cat, msg in logs)

    logs.clear()
    istanbul_path.unlink()
    lcov_path = cov_dir / "lcov.info"
    lcov_path.write_text("garbage content\nnot valid lcov\n", encoding="utf-8")
    res_lcov = measure_ts_diff_coverage(tmp_path, {"src/app.ts": {1}})
    assert res_lcov["available"] is False
    assert res_lcov["ok"] is True
    assert "reason" in res_lcov and "lcov_no_valid_records" in res_lcov["reason"]
    assert any(cat == "ts_diff_coverage" and "lcov_no_valid_records" in msg for cat, msg in logs)

    logs.clear()
    lcov_path.write_text("SF:src/app.ts\nDA:bad,hits\nend_of_record\n", encoding="utf-8")
    res_no_da = measure_ts_diff_coverage(tmp_path, {"src/app.ts": {1}})
    assert res_no_da["available"] is False
    assert "reason" in res_no_da and "lcov_no_valid_da_records" in res_no_da["reason"]
    assert any(cat == "ts_diff_coverage" and "lcov_no_valid_da_records" in msg for cat, msg in logs)

    # Mesmo quando um artefato válido está presente, o artefato irmão corrompido ainda emite log diagnóstico.
    logs.clear()
    lcov_path.write_text("SF:src/app.ts\nDA:1,2\nend_of_record\n", encoding="utf-8")
    istanbul_path.write_text("{broken", encoding="utf-8")
    res_mixed = measure_ts_diff_coverage(tmp_path, {"src/app.ts": {1}})
    assert res_mixed["available"] is True
    assert res_mixed["ok"] is True
    assert res_mixed["covered_lines"] == 1
    assert any(cat == "ts_diff_coverage" and "json_decode_error" in msg for cat, msg in logs)


def test_ts_diff_coverage_adapter_rejects_dot_target_and_negative_sentinel_hits(tmp_path: Path) -> None:
    """Alvo resolvido como '.' é rejeitado e _merge_parsed_records não persiste sentinela -1."""
    ghost_root = (tmp_path / "root.ts").resolve(strict=False)
    assert ts_diff_coverage_adapter._resolve_contained_ts_diff_target(ghost_root, str(ghost_root)) is None

    ws_root = tmp_path / "ws"
    (ws_root / "src").mkdir(parents=True)
    ok_file = ws_root / "src" / "ok.ts"
    ok_file.write_text("export const a = 1;\n", encoding="utf-8")
    root_res = ws_root.resolve()

    resolved = ts_diff_coverage_adapter._resolve_contained_ts_diff_target(root_res, "src/ok.ts")
    assert resolved == ("src/ok.ts", ok_file.resolve())

    merged: dict[str, dict[int, int]] = {}
    ts_diff_coverage_adapter._merge_parsed_records({"src/ok.ts": {1: -1, 2: 0, 3: 2}}, root_res, root_res, merged)
    assert merged == {"src/ok.ts": {2: 0, 3: 2}}

    ts_diff_coverage_adapter._merge_parsed_records({"src/ok.ts": {2: 5, 3: 1}}, root_res, root_res, merged)
    assert merged == {"src/ok.ts": {2: 5, 3: 2}}


def test_ts_hygiene_template_escape_line_tracking_and_destructured_arrow_test_blocks() -> None:
    """Escapes em template strings preservam line_no exato e arrow functions com destructuring auditam o corpo real."""
    src_same_line = "const s = `a\\`b`;\n// @ts-ignore\n"
    _, _, comments_same = scan_ts_source(src_same_line)
    assert comments_same == [(2, " @ts-ignore", False)]
    viols_same = find_unjustified_ts_suppressions(src_same_line)
    assert len(viols_same) == 1
    assert viols_same[0].startswith("Linha 2:")

    src_escaped_nl = "const s = `line1\\\nline2`;\n// @ts-ignore\n"
    _, _, comments_nl = scan_ts_source(src_escaped_nl)
    assert comments_nl == [(3, " @ts-ignore", False)]
    viols_nl = find_unjustified_ts_suppressions(src_escaped_nl)
    assert len(viols_nl) == 1
    assert viols_nl[0].startswith("Linha 3:")

    assert audit_ts_test_blocks('test("with fixture", ({ fixture }) => { expect(fixture.val).toBe(42); });\n') == []
    assert audit_ts_test_blocks('it("concise", ({ a }) => expect(a).toBe(7));\n') == []
    assert audit_ts_test_blocks('test("trad", function () { expect(val).toBe(1); });\n') == []
    shallow_destr = audit_ts_test_blocks('test("shallow destr", ({ fixture }) => { expect(fixture).toBeDefined(); });\n')
    assert len(shallow_destr) == 1
    assert "asserções rasas" in shallow_destr[0]
    shallow_concise = audit_ts_test_blocks('it("concise shallow", ({ a }) => expect(a).toBeDefined());\n')
    assert len(shallow_concise) == 1
    assert "asserções rasas" in shallow_concise[0]


def test_mutation_batch_skips_ts_test_files_across_all_filter_branches(tmp_path: Path) -> None:
    """run_parallel_mutation_batch ignora arquivos TS filtrados por rel_to_path, is_test_code_file ou is_ts_test_file."""
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "package.json").write_text(json.dumps({"devDependencies": {"vitest": "^2.0.0"}}), encoding="utf-8")

    prod_file = tmp_path / "src" / "prod.ts"
    prod_file.write_text("// Role: policy\nexport function calc(x: number) { return x + 1; }\n", encoding="utf-8")
    in_rel_file = tmp_path / "src" / "in_rel_map.ts"
    in_rel_file.write_text("// Role: policy\nexport const a = 1;\n", encoding="utf-8")
    helper_file = tmp_path / "tests" / "fixture_helper.ts"
    helper_file.write_text("// Role: policy\nexport const b = 2;\n", encoding="utf-8")
    ts_test_file = tmp_path / "src" / "prod.test.ts"
    ts_test_src = '// Role: policy\nimport { calc } from "./prod";\nexpect(calc(1)).toBe(2);\n'
    ts_test_file.write_text(ts_test_src, encoding="utf-8")

    called: list[str] = []

    def fake_ts_trial(target_path: str, ws_root: Path, target_lines: set[int] | None, **kwargs: object) -> dict[str, object]:
        called.append(Path(target_path).name)
        return {"success": True, "mutants_tested": 1, "killed": 1, "survived": []}

    res = run_parallel_mutation_batch(
        tmp_path,
        touched_files=[
            "src/prod.ts",
            "src/in_rel_map.ts",
            "tests/fixture_helper.ts",
            "src/prod.test.ts",
        ],
        rel_to_path={"src/in_rel_map.ts": in_rel_file},
        rel_test_sources={"src/prod.test.ts": ts_test_src},
        ordered_exec_keys=[],
        test_ref_index={},
        diff_lines_cf={
            "src/prod.ts": {2},
            "src/in_rel_map.ts": {2},
            "tests/fixture_helper.ts": {2},
            "src/prod.test.ts": {2},
        },
        effective_py="python",
        ts_trial_fn=fake_ts_trial,
    )
    assert res["ok"] is True
    assert res["mutants_tested"] == 1
    assert res["mutants_survived"] == 0
    assert called == ["prod.ts"]

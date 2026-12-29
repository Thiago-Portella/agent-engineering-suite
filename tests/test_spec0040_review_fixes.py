# Role: adapter
"""Testes das correções de revisão da Spec 0040 (crit-0040-03): semântica Istanbul getLineCoverage e observabilidade."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from suite.adapters import module_scanner_adapter as msa
from suite.adapters import mutation_batch_adapter as mba
from suite.adapters import ts_diff_coverage_adapter
from suite.adapters import verification_state_adapter as vsa
from suite.adapters.mutation_batch_adapter import run_parallel_mutation_batch
from suite.adapters.ts_diff_coverage_adapter import measure_ts_diff_coverage
from suite.policies import change_impact_policy as cip
from suite.policies import code_hygiene_policy as chp
from suite.policies import sensitive_path_policy as spp
from suite.services.project_db_service import project_init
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


def test_js_ts_tooling_and_declaration_files_exempt_from_role_but_keep_suppressions_guard() -> None:
    """Configs *.config.{ts,js} e *.d.ts dispensam Role:, mas bloqueiam @ts-ignore; módulos reais seguem exigindo Role:."""
    tooling_paths = (
        "cloud/api/vitest.config.ts", "vite.config.ts", "jest.config.js",
        "cloud/api/src/env.d.ts", "cloudflare-env.d.ts",
        ".eslintrc.js", ".prettierrc.js", ".babelrc.js", ".stylelintrc.js", ".mocharc.js",
    )
    for rel in tooling_paths:
        assert chp.is_js_ts_tooling_or_declaration_file(rel) is True, rel
        assert chp.is_production_code_file(rel) is False, rel
        assert chp.validate_code_hygiene(rel, "export default { test: true };\n", is_new_file=True) == [], rel
        suppressed = chp.validate_code_hygiene(rel, "// @ts-ignore\nexport default { test: true };\n", is_new_file=True)
        assert suppressed and any("@ts-ignore" in msg for msg in suppressed), rel

    for rc_mod in (".eslintrc.cjs", ".eslintrc.mjs"):
        assert chp.is_js_ts_tooling_or_declaration_file(rc_mod) is True, rc_mod
        assert chp.is_production_code_file(rc_mod) is False, rc_mod

    prod_paths = (
        "src/app_config.ts", "src/config.ts", "src/packaging_config.py",
        "src/.config.ts", "src/.d.ts", "src/d.ts",
        "src/..config.ts", "src/..d.ts", "src/ .config.ts", "src/ .d.ts", "src/..rc.js", "src/.rc.js",
    )
    for rel in prod_paths:
        assert chp.is_js_ts_tooling_or_declaration_file(rel) is False, rel
        assert chp.is_production_code_file(rel) is True, rel
        sample = "VALUE = 1\n" if rel.endswith(".py") else "export const value = 1;\n"
        missing_role = chp.validate_code_hygiene(rel, sample, is_new_file=True)
        assert missing_role and any("Role:" in msg for msg in missing_role), rel


def test_verify_and_mutation_batch_skip_ts_tooling_and_declaration_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """verify não exige teste AST para vitest.config.ts/env.d.ts e mutation_batch gera 0 jobs para vitest.config.ts."""
    ws = tmp_path / "ts_tooling_ws"
    (ws / "cloud" / "api" / "src").mkdir(parents=True)
    (ws / "cloud" / "api" / "tests").mkdir(parents=True)
    (ws / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "^2.0.0"}}),
        encoding="utf-8",
    )
    (ws / "cloud" / "api" / "vitest.config.ts").write_text(
        "// Role: adapter\nexport const timeout = 10 + 5;\n",
        encoding="utf-8",
    )
    (ws / "cloud" / "api" / "src" / "env.d.ts").write_text(
        "export interface Env { DB: string }\n",
        encoding="utf-8",
    )
    (ws / "cloud" / "api" / "src" / "app_config.ts").write_text(
        "// Role: policy\nexport function calc(x: number) { return x + 1; }\n",
        encoding="utf-8",
    )
    test_src = (
        'import { expect, test } from "vitest";\n'
        'import { calc } from "../src/app_config";\n'
        'test("calc", () => { expect(calc(1)).toBe(2); });\n'
    )
    (ws / "cloud" / "api" / "tests" / "app_config.test.ts").write_text(test_src, encoding="utf-8")

    monkeypatch.setattr(
        vsa,
        "run_silent",
        lambda argv, **kw: subprocess.CompletedProcess(args=list(argv), returncode=0, stdout="1 passed\n", stderr=""),
    )
    rv = vsa.execute_full_workspace_verification(
        str(ws),
        touched_files=[],
        new_prod_files=["cloud/api/vitest.config.ts", "cloud/api/src/env.d.ts"],
    )
    assert rv["ok"] is True, rv
    assert "Novos módulos de produção sem referência em testes" not in str(rv.get("error") or "")

    diff_lines_cf = {
        "cloud/api/vitest.config.ts": {2},
        "cloud/api/src/app_config.ts": {2},
    }
    rel_test_sources = {"cloud/api/tests/app_config.test.ts": test_src}
    jobs = mba._prepare_mutation_jobs(
        ws.resolve(),
        touched_files=["cloud/api/vitest.config.ts", "cloud/api/src/app_config.ts"],
        rel_to_path={},
        rel_test_sources=rel_test_sources,
        ordered_exec_keys=[],
        test_ref_index={},
        diff_lines_cf=diff_lines_cf,
        effective_py="python",
        custom_mut_cmd="",
    )
    assert [tp.name for _, tp, *_ in jobs] == ["app_config.ts"]

    called: list[str] = []

    def fake_ts_trial(target_path: str, ws_root: Path, target_lines: set[int] | None, **kwargs: object) -> dict[str, object]:
        called.append(Path(target_path).name)
        return {"success": True, "mutants_tested": 1, "killed": 1, "survived": []}

    batch = mba.run_parallel_mutation_batch(
        ws,
        touched_files=["cloud/api/vitest.config.ts", "cloud/api/src/app_config.ts"],
        rel_to_path={},
        rel_test_sources=rel_test_sources,
        ordered_exec_keys=[],
        test_ref_index={},
        diff_lines_cf=diff_lines_cf,
        effective_py="python",
        ts_trial_fn=fake_ts_trial,
    )
    assert batch["ok"] is True
    assert batch["mutants_tested"] == 1
    assert batch["mutants_survived"] == 0
    assert called == ["app_config.ts"]


def test_generated_coverage_and_wrangler_dirs_ignored_by_dirty_hygiene_and_git_inspect(fast_git_repo: Path) -> None:
    """Diretórios gerados (coverage/lcov-report, .wrangler) são ignorados por dirty, hygiene e inspect_git_modified_code_files."""
    cov_rel = "cloud/api/coverage/lcov-report/block-navigation.js"
    wrangler_rel = "cloud/api/.wrangler/tmp/worker.js"
    app_rel = "cloud/api/src/app.ts"

    assert cip.is_dirty_tracked_file(cov_rel) is False
    assert cip.is_dirty_tracked_file(wrangler_rel) is False
    assert cip.is_dirty_tracked_file(app_rel) is True
    assert chp.is_production_code_file(cov_rel) is False
    assert chp.is_test_code_file(cov_rel) is False
    assert chp.is_production_code_file(wrangler_rel) is False
    assert chp.is_test_code_file(wrangler_rel) is False
    assert chp.is_test_code_file("cloud/api/coverage/lcov-report/nav.test.js") is False
    assert {"coverage", "lcov-report", ".wrangler"} <= spp.NON_PROD_DIR_PARTS
    assert spp.is_sensitive_production_path("cloud/api/coverage/auth.js") is False
    assert spp.is_sensitive_production_path("cloud/api/.wrangler/auth.js") is False
    assert chp.validate_code_hygiene(cov_rel, "/* eslint-disable */\nfunction x(){}", is_new_file=True) == []
    assert chp.validate_code_hygiene(wrangler_rel, "function x(){}", is_new_file=True) == []

    (fast_git_repo / ".gitignore").write_text("cloud/*/coverage/\n", encoding="utf-8")
    for rel, body in (
        (cov_rel, "/* eslint-disable */\nfunction nav() { return 1; }\n"),
        (wrangler_rel, "export default { fetch() { return new Response('ok'); } };\n"),
        (app_rel, "// Role: adapter\nexport const ready = true;\n"),
    ):
        target = fast_git_repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")

    found = vsa.inspect_git_modified_code_files(fast_git_repo)
    found_rels = {p.relative_to(fast_git_repo.resolve()).as_posix() for p in found}
    assert app_rel in found_rels
    assert cov_rel not in found_rels
    assert not any("coverage/" in rel or ".wrangler/" in rel for rel in found_rels)


def test_ts_diff_target_scanner_and_test_walk_ignore_generated_and_tooling(tmp_path: Path) -> None:
    """_resolve_contained_ts_diff_target, scan_disk_modules e _collect_workspace_test_map ignoram gerados e tooling JS/TS."""
    ws = tmp_path / "ws_hotfix"
    files = {
        "cloud/api/src/app.ts": "// Role: adapter\nexport const ok = true;\n",
        "cloud/api/src/env.d.ts": "export interface Env { DB: string }\n",
        "cloud/api/vitest.config.ts": "export default { test: true };\n",
        "cloud/api/Coverage/lcov-report/block-navigation.js": "function nav() { return 1; }\n",
        "cloud/api/Coverage/lcov-report/nav.test.js": "test('x', () => expect(1).toBe(1));\n",
        "cloud/web/coverage/lcov-report/block-navigation.js": "function nav() { return 1; }\n",
        "cloud/api/.wrangler/tmp/worker.js": "export default {};\n",
    }
    for rel, body in files.items():
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")

    root_res = ws.resolve()
    for ignored in (
        "cloud/web/coverage/lcov-report/block-navigation.js",
        "cloud/api/Coverage/lcov-report/block-navigation.js",
        "cloud/api/.wrangler/tmp/worker.js",
        "cloud/api/vitest.config.ts",
        "cloud/api/src/env.d.ts",
    ):
        assert ts_diff_coverage_adapter._resolve_contained_ts_diff_target(root_res, ignored) is None, ignored
    assert ts_diff_coverage_adapter._resolve_contained_ts_diff_target(root_res, "cloud/api/src/app.ts") is not None

    assert [m["path"] for m in msa.scan_disk_modules(ws)] == ["cloud/api/src/app.ts"]
    project_init(str(ws), name="hotfix", summary="s", source_roots=["cloud/api"])
    assert [m["path"] for m in msa.scan_disk_modules(ws)] == ["cloud/api/src/app.ts"]
    assert vsa._collect_workspace_test_map(root_res) == {}

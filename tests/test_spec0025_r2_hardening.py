# Role: adapter
"""Regressões R2 da Spec 0025: hardening de segurança, diff-coverage, parser de hunks, rigor AST e higiene."""

from __future__ import annotations

import ast, inspect, json, os, subprocess, sys
from pathlib import Path
from typing import Any
import pytest
from suite.adapters import mutation_runner_adapter as mra, verification_state_adapter as vsa
from suite.adapters.diff_coverage_adapter import _resolve_contained_py_target, build_diff_cov_sitecustomize, measure_python_diff_coverage
from suite.adapters.git_diff_stats_adapter import measure_changed_line_numbers_by_file, measure_changed_lines_by_file
from suite.adapters.mutation_runner_adapter import parse_safe_test_argv, run_isolated_mutation_trial
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.adapters.verification_state_adapter import execute_full_workspace_verification
from suite.policies import mutation_scope_policy
from suite.policies.test_rigor_policy import audit_python_test_rigor, parse_git_diff_added_lines
from suite.services.review_certification_service import run_incremental_mutation_check


def _rigor(src: str) -> list[str]:
    return audit_python_test_rigor(ast.parse(src))


def test_r2_sec_high1_mutation_runner_decoy_cwd_and_path_hygiene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "mut_sec_ws"
    for d in ("src", "sub", "tests", ".venv"):
        (ws / d).mkdir(parents=True)
    tgt = ws / "src" / "calc_policy.py"
    tgt.write_text("# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (ws / "tests" / "test_calc.py").write_text("from src.calc_policy import calc\ndef test_c():\n    assert calc(1) == 2\n", encoding="utf-8")
    (ws / ".venv" / "test_skip.py").write_text("def test_s():\n    assert 1 == 1\n", encoding="utf-8")
    scanned = mra._scan_project_files(ws.resolve(), "test_*.py")
    assert "tests/test_calc.py" in scanned and ".venv/test_skip.py" not in scanned
    decoy, sub_decoy = ws / "python.exe", ws / "sub" / "python.exe"
    decoy.write_text("", encoding="utf-8"); sub_decoy.write_text("", encoding="utf-8")

    for r in (None, run_silent, mra.run_silent):
        blocked = run_isolated_mutation_trial(str(tgt), f'"{decoy}" -m pytest', max_mutants=2, cwd_override=ws, use_cache=False, runner=r)
        assert blocked["success"] is False and blocked.get("error")

    monkeypatch.chdir(ws)
    rel_argv = parse_safe_test_argv("python.exe -m pytest", python_resolver=lambda: "/safe/bin/python")
    dot_argv = parse_safe_test_argv("./python.exe -m pytest", python_resolver=lambda: "/safe/bin/python")
    abs_argv = parse_safe_test_argv(f'"{sys.executable}" -m pytest', python_resolver=lambda: "/unused/python")
    assert rel_argv[0] == "/safe/bin/python" and dot_argv[0] == "/safe/bin/python" and abs_argv[0] == sys.executable

    seen_paths: list[str] = []

    def _cap_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen_paths.append(env.get("PATH", ""))
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="killed")

    ws_cf, sub_cf = str(ws.resolve()).casefold(), str((ws / "sub").resolve()).casefold()
    for exe_cand in (decoy, sub_decoy):
        seen_paths.clear()
        res = run_isolated_mutation_trial(str(tgt), f'"{exe_cand}" -m pytest', max_mutants=1, cwd_override=ws, use_cache=False, runner=_cap_runner)
        assert res["success"] is True and len(seen_paths) == 1
        entries_cf = [p.strip().rstrip("\\/").casefold() for p in seen_paths[0].split(os.pathsep) if p.strip()]
        assert ws_cf not in entries_cf and sub_cf not in entries_cf

    seen_paths.clear()
    ok_ext = run_isolated_mutation_trial(str(tgt), f'"{sys.executable}" -m pytest', max_mutants=1, cwd_override=ws, use_cache=False, runner=_cap_runner)
    ext_entries_cf = [p.strip().rstrip("\\/").casefold() for p in seen_paths[0].split(os.pathsep) if p.strip()]
    assert ok_ext["success"] is True and str(Path(sys.executable).parent).rstrip("\\/").casefold() in ext_entries_cf
    assert ws_cf not in ext_entries_cf


def test_r2_sec_high2_diff_coverage_rc_per_process_conftest_and_real_pytest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "diff_cov_r2"
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    tgt, tfile = ws / "src" / "math_policy.py", ws / "tests" / "test_math.py"
    tgt.write_text("# Role: policy\ndef calc(x: int) -> int:\n    y = x + 1\n    return y * 2\n", encoding="utf-8")
    tsrc = "from math_policy import calc\ndef test_calc():\n    assert calc(2) == 6\n"
    tfile.write_text(tsrc, encoding="utf-8")
    conftest_p, ts_p, rs_p = ws / "tests" / "conftest.py", ws / "tests" / "extra.test.ts", ws / "tests" / "extra_test.rs"
    conftest_p.write_text("from hypothesis import settings\n", encoding="utf-8")
    ts_p.write_text("import { calc } from 'math_policy';\n", encoding="utf-8")
    rs_p.write_text("use math_policy;\n", encoding="utf-8")

    def _rc1_runner(rel_out: str):
        def _run(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
            out_f = Path(env["PYTHONPATH"].split(os.pathsep)[0]) / rel_out
            out_f.parent.mkdir(parents=True, exist_ok=True)
            out_f.write_text("{}", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="failed")
        return _run

    for rel_out in ("diff_cov.json", "cov_out/diff_cov_1_1.json"):
        rc1_res = measure_python_diff_coverage(ws, {"src/math_policy.py": {3, 4}}, {"tests/test_math.py": tsrc}, {"tests/test_math.py": tfile}, py_exe=sys.executable, runner=_rc1_runner(rel_out))
        assert rc1_res["available"] is False and rc1_res["ok"] is True

    decoy = ws / "python.exe"
    decoy.write_text("", encoding="utf-8")
    decoy_res = measure_python_diff_coverage(ws, {"src/math_policy.py": {3, 4}}, {"tests/test_math.py": tsrc}, {"tests/test_math.py": tfile}, py_exe=str(decoy), runner=run_silent)
    assert decoy_res["ok"] is False and decoy_res["available"] is False and decoy_res.get("error")

    seen_calls: list[tuple[list[str], dict[str, str]]] = []

    def _merge_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen_calls.append((list(argv), dict(env)))
        out_dir = Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "cov_out"
        (out_dir / "diff_cov_101_1.json").write_text(json.dumps({"src/math_policy.py": [3]}), encoding="utf-8")
        (out_dir / "diff_cov_202_2.json").write_text(json.dumps({"src/math_policy.py": [4]}), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")

    rel_srcs = {"tests/test_math.py": tsrc, "tests/conftest.py": "from hypothesis import settings\n", "tests/extra.test.ts": "math_policy", "tests/extra_test.rs": "math_policy"}
    rel_paths = {"tests/test_math.py": tfile, "tests/conftest.py": conftest_p, "tests/extra.test.ts": ts_p, "tests/extra_test.rs": rs_p}
    merged = measure_python_diff_coverage(ws, {"src/math_policy.py": {3, 4}}, rel_srcs, rel_paths, py_exe=sys.executable, runner=_merge_runner)
    assert merged["available"] is True and merged["ok"] is True and merged["covered_lines"] == 2 and merged["ratio"] == 1.0
    argv0, env0 = seen_calls[0]
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD" not in env0
    assert any("test_math.py" in a for a in argv0)
    assert not any(bad in a for a in argv0 for bad in ("conftest.py", "extra.test.ts", "extra_test.rs"))

    seen_calls.clear()
    measure_python_diff_coverage(ws, {"src/math_policy.py": {3, 4}}, {"tests/test_math.py": tsrc, "tests/conftest.py": "# clean\n"}, {"tests/test_math.py": tfile, "tests/conftest.py": conftest_p}, py_exe=sys.executable, runner=_merge_runner)
    assert seen_calls[0][1].get("PYTEST_DISABLE_PLUGIN_AUTOLOAD") == "1"

    real_ws = tmp_path / "real_pytest_cov"
    (real_ws / "src").mkdir(parents=True)
    (real_ws / "tests").mkdir(parents=True)
    (real_ws / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (real_ws / "src" / "mini_policy.py").write_text("# Role: policy\ndef dbl(n: int) -> int:\n    v = n + 1\n    return v * 2\n", encoding="utf-8")
    rt_file, rt_src = real_ws / "tests" / "test_mini.py", "from mini_policy import dbl\ndef test_dbl():\n    assert dbl(3) == 8\n"
    rt_file.write_text(rt_src, encoding="utf-8")
    real_cov = measure_python_diff_coverage(real_ws, {"src/mini_policy.py": {3, 4}}, {"tests/test_mini.py": rt_src}, {"tests/test_mini.py": rt_file}, py_exe=sys.executable)
    assert real_cov["available"] is True and real_cov["ok"] is True and real_cov["ratio"] == 1.0 and real_cov["covered_lines"] == 2
    assert not list(real_ws.rglob(".coverage*"))

    pp_dir = tmp_path / "pp_out"
    sc_src = build_diff_cov_sitecustomize({str(tgt.resolve()): "src/math_policy.py"}, pp_dir, per_process=True)
    ns: dict[str, Any] = {}
    exec(compile(sc_src.replace('getattr(sys, "monitoring", None)', "None"), "sitecustomize.py", "exec"), ns)
    try:
        exec(compile(tgt.read_text(encoding="utf-8"), str(tgt.resolve()), "exec"), {})
    finally:
        ns["_flush"]()
    assert len(list(pp_dir.glob("diff_cov_*.json"))) == 1 and not list(pp_dir.glob("*.tmp"))

    inner_link = ws / "src" / "inner_link.py"
    try:
        os.symlink(str(tgt), str(inner_link))
    except OSError:
        inner_link.write_text("# Role: policy\nX = 1\n", encoding="utf-8")
        monkeypatch.setattr(Path, "is_symlink", lambda self: self.name == "inner_link.py")
    inner_resolved = _resolve_contained_py_target(ws.resolve(), "src/inner_link.py")
    assert inner_resolved is not None and inner_resolved[1].is_relative_to(ws.resolve())


def test_r2_sec_high3_parse_git_diff_hunk_state_machine_and_anti_spoof() -> None:
    tricky = (
        "diff --git a/src/real.py b/src/real.py\n--- a/src/real.py\n+++ b/src/real.py\n"
        "@@ -1,0 +2,3 @@\n+++ /dev/null\n+++ b/fake.py\n+x = 1\n"
        "@@ -20,0 +21,2 @@\n+a = 10\n+b = 20\n"
        "diff --git a/src/second.py b/src/second.py\n--- a/src/second.py\n+++ b/src/second.py\n"
        "@@ -5,2 +5,2 @@\n keep = 0\n-old = 1\n+new = 2\n\\ No newline at end of file\n"
    )
    parsed = parse_git_diff_added_lines(tricky)
    assert parsed == {"src/real.py": {2, 3, 4, 21, 22}, "src/second.py": {5, 6}}
    assert "fake.py" not in parsed

    spoof = "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1,0 +1,2 @@\n+++ b/src/target.py\n+@@ -1,0 +1,1 @@\n"
    assert parse_git_diff_added_lines(spoof, target_paths={"src/target.py"}) == {}


def test_r2_sec_high4_mutation_exit_345_and_vsa_symlink_conftest_exclusion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "vsa_r2_ws"; (ws / "src").mkdir(parents=True); (ws / "tests").mkdir(parents=True)
    mod, t_ok = ws / "src" / "item_policy.py", ws / "tests" / "test_item.py"
    mod.write_text("# Role: policy\ndef inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    t_ok.write_text("from item_policy import inc\ndef test_inc():\n    assert inc(1) == 2\n", encoding="utf-8")
    (ws / "tests" / "test_unrelated.py").write_text("def test_u():\n    assert 2 == 2\n", encoding="utf-8")
    (ws / "tests" / "conftest.py").write_text("from hypothesis import settings\n", encoding="utf-8")
    (ws / "tests" / "front.test.ts").write_text("import { inc } from 'item_policy';\n", encoding="utf-8")
    assert vsa._can_run_plain_python_tests({Path("tests/t.py"): "def test_x():\n    assert 1 == 1\n"}) is True and vsa._can_run_plain_python_tests({Path("tests/t.py"): "import pytest\ndef test_x():\n    pass\n"}) is False and vsa._can_run_plain_python_tests({Path("tests/t.ts"): "const x = 1;"}) is False

    for bad_rc in (3, 4, 5):
        err_res = run_isolated_mutation_trial(str(mod), f'"{sys.executable}" -m pytest', max_mutants=2, cwd_override=ws, use_cache=False, runner=lambda argv, _rc=bad_rc, **_kw: subprocess.CompletedProcess(argv, _rc, stdout="", stderr="err"))
        assert err_res["success"] is False and f"exit {bad_rc}" in str(err_res.get("error", "")) and "killed" not in err_res
    ok_kill = run_isolated_mutation_trial(str(mod), f'"{sys.executable}" -m pytest', max_mutants=1, cwd_override=ws, use_cache=False, runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, stdout="", stderr=""))
    ut_kill = run_isolated_mutation_trial(str(mod), f'"{sys.executable}" -m unittest', max_mutants=1, cwd_override=ws, use_cache=False, runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 5, stdout="", stderr=""))
    assert ok_kill["success"] is True and ok_kill["killed"] == 1 and ut_kill["success"] is True and ut_kill["killed"] == 1

    outside_test, ext_link, orig_collect = tmp_path / "outside_test.py", ws / "tests" / "test_ext_link.py", vsa._collect_workspace_test_map
    outside_test.write_text("def test_out():\n    assert 1 == 1\n", encoding="utf-8")
    try:
        os.symlink(str(outside_test), str(ext_link))
    except OSError:
        monkeypatch.setattr(vsa, "_collect_workspace_test_map", lambda root: {**orig_collect(root), outside_test: outside_test.read_text(encoding="utf-8")})

    captured: list[tuple[str, bool]] = []
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "error": ""})
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "smoke", "error": ""})
    monkeypatch.setattr(vsa, "measure_python_diff_coverage", lambda *_a, **_kw: {"ok": True, "available": False, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 0, "total_lines": 0, "uncovered_by_file": {}})
    monkeypatch.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *_a, **_kw: {"src/item_policy.py": {3}})
    monkeypatch.setattr(vsa, "run_silent", lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr=""))
    monkeypatch.setattr(vsa, "execute_mutation_trial", lambda _tf, tc, **kw: (captured.append((tc, bool(kw.get("disable_plugin_autoload", True)))), {"success": True, "mutants_tested": 1, "killed": 1, "survived": []})[1])
    ver = execute_full_workspace_verification(str(ws), [str(mod)], [str(mod)], max_auto_mutants=2)
    assert ver["ok"] is True and len(captured) == 1
    cmd_str, disable_autoload = captured[0]
    assert "test_item.py" in cmd_str and disable_autoload is False
    assert all(bad not in cmd_str for bad in ("conftest.py", "front.test.ts", "outside_test.py", "test_ext_link.py", "test_unrelated.py"))


def test_r2_gap_rigor_or_tautologies_patch_self_canceling_and_hybrid_weak() -> None:
    for snippet in (
        "def test_or1(x):\n    assert x == 1 or True\n", "def test_or2(cond):\n    assert cond or 1 == 1\n",
        "def test_or3(cond):\n    assert cond or not False\n", "def test_or4(cond, xs):\n    assert cond or len(xs) >= 0\n",
    ):
        assert any("tautológica" in e for e in _rigor(snippet)), snippet
    assert _rigor("def test_or_ok(x):\n    assert x == 1 or x == 2\n") == []

    for snippet in (
        "from unittest.mock import patch\ndef test_p1(mod):\n    with patch('pkg.mod.fn', return_value=1):\n        assert mod.fn() == 1\n",
        "from unittest.mock import patch\n@patch('pkg.mod.fn', return_value=1)\ndef test_p2(_m, mod):\n    assert mod.fn() == 1\n",
        "def test_p3(mocker, mod):\n    mocker.patch(target='pkg.mod.fn', return_value=1)\n    assert mod.fn() == 1\n",
    ):
        assert any("self-canceling" in e for e in _rigor(snippet)), snippet
    assert _rigor("from unittest.mock import patch\ndef test_pd(cfg):\n    with patch.dict(cfg, {'k': 'v'}):\n        assert cfg['k'] == 'v'\n") == []

    hybrid_sep = "from unittest.mock import Mock\ndef test_h1(res):\n    m = Mock()\n    m()\n    assert m.called\n    assert res is not None\n"
    hybrid_and = "from unittest.mock import Mock\ndef test_h2(res):\n    m = Mock()\n    m()\n    assert m.called and res is not None\n"
    hybrid_ok = "from unittest.mock import Mock\ndef test_h_ok(res):\n    m = Mock()\n    m()\n    assert m.called\n    assert res == 42\n"
    assert any("rasas ou metadados" in e for e in _rigor(hybrid_sep))
    assert any("rasas ou metadados" in e for e in _rigor(hybrid_and))
    assert _rigor(hybrid_ok) == []


def test_r2_gap_orphans_and_git_diff_mnemonic_noprefix_flags(tmp_path: Path) -> None:
    assert hasattr(mutation_scope_policy, "ast_references_module") is False
    assert "target_lines" not in inspect.signature(run_incremental_mutation_check).parameters
    fake_repo = tmp_path / "git_ws"
    (fake_repo / ".git").mkdir(parents=True)
    seen_argvs: list[list[str]] = []
    cap_git = lambda argv, **_kw: (seen_argvs.append(list(argv)), subprocess.CompletedProcess(argv, 0, stdout="", stderr=""))[1]
    measure_changed_lines_by_file(fake_repo, runner=cap_git)
    measure_changed_line_numbers_by_file(fake_repo, runner=cap_git)
    diff_calls = [a for a in seen_argvs if "diff" in a]
    assert len(diff_calls) == 2
    for argv in diff_calls:
        assert "diff.mnemonicPrefix=false" in argv and "diff.noprefix=false" in argv
        assert argv[argv.index("diff.mnemonicPrefix=false") - 1] == "-c"
        assert argv[argv.index("diff.noprefix=false") - 1] == "-c"

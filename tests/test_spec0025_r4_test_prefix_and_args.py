# Role: adapter
"""Regressões R4 da Spec 0025: identidade test_ em src/, cross-layer, HIGH-1/2 e MEDIUM-1/2."""

from __future__ import annotations

import json, os, subprocess, sys
from pathlib import Path
from typing import Any
import pytest

from suite.adapters import git_diff_stats_adapter as gds
from suite.adapters import mutation_runner_adapter as mra
from suite.adapters import verification_state_adapter as vsa
from suite.adapters.diff_coverage_adapter import build_diff_cov_sitecustomize, measure_python_diff_coverage
from suite.adapters.git_diff_stats_adapter import measure_changed_line_numbers_by_file
from suite.adapters.mutation_runner_adapter import _collect_relevant_test_entries, parse_safe_test_argv
from suite.adapters.verification_state_adapter import _collect_workspace_test_map, execute_full_workspace_verification
from suite.policies.change_impact_policy import exceeds_substantial_change_threshold
from suite.policies.code_hygiene_policy import is_production_code_file, is_test_code_file, validate_code_hygiene
from suite.policies.path_identity_policy import is_test_module_path
from suite.policies.python_ast_guard import validate_python_ast_guard
from suite.policies.review_verification_policy import is_test_path, normalize_and_validate_verification_rows
from suite.policies.sensitive_path_policy import is_sensitive_production_path
from suite.policies.test_rigor_policy import find_untested_modules_ast
from suite.services.verification_service import check_file_gates


def test_r4_path_identity_is_test_module_path_all_branches_and_mutants() -> None:
    cases: tuple[tuple[str, bool], ...] = (
        ("", False), ("src/suite/policies/test_rigor_policy.py", False),
        ("src/suite/policies/test_speed_policy.py", False), ("src/test_foo.py", False),
        ("pkg/policies/test_x_policy.py", False), ("pkg/test_x.py", True),
        ("test_x_policy.py", True), ("tests/test_rigor_policy.py", True),
        ("tests/conftest.py", True), ("src/conftest.py", False),
        ("Domain/OrderTests.cs", True), ("Domain/Order.cs", False),
        ("src/my_tests.py", False), ("src/foo/bar.test.ts", True),
        ("src/foo/bar_test.py", True), ("src/app.py", False),
    )
    for path, expected in cases:
        assert is_test_module_path(path) is expected, path
    assert is_test_module_path("conftest.py", include_conftest=True) is True
    assert is_test_module_path("conftest.py", include_conftest=False) is False
    assert is_test_module_path("src/conftest.py", include_conftest=True) is False
    assert is_test_module_path("src/conftest.py", include_conftest=False) is False
    assert is_test_module_path("tests/conftest.py", include_conftest=False) is True


def test_r4_cross_layer_test_prefix_prod_classification_and_verify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for prod_mod in ("src/suite/policies/test_rigor_policy.py", "src/suite/policies/test_speed_policy.py"):
        assert is_production_code_file(prod_mod) is True
        assert is_test_code_file(prod_mod) is False
        assert is_test_path(prod_mod) is False

    assert is_test_code_file("") is False
    assert is_test_code_file("README.md") is False
    assert is_test_code_file("node_modules/test_x.py") is False
    assert is_test_code_file("conftest.py") is False
    assert is_test_code_file("tests/test_rigor_policy.py") is True
    assert is_production_code_file("src/conftest.py") is False

    rows, errs = normalize_and_validate_verification_rows([{
        "kind": "criterion", "target_id": "0025-c1", "outcome": "fulfilled_full",
        "writer_ref": "src/suite/policies/test_rigor_policy.py:133",
        "consumer_ref": "src/suite/policies/python_ast_guard.py:92",
        "test_ref": "tests/test_spec0025_r4_test_prefix_and_args.py:27",
        "notes": "AST rigor enforced end-to-end on test_rigor_policy.",
    }])
    assert errs == [] and len(rows) == 1

    ast_viols = validate_python_ast_guard("src/suite/policies/test_rigor_policy.py", "# Role: policy\nimport os\ndef f(): return 1\n")
    assert any("os" in v and "policy" in v for v in ast_viols)
    body_350 = "# Role: policy\n" + "\n".join("# pad" for _ in range(349))
    body_352 = "# Role: policy\n" + "\n".join(f"X_{i}=1" for i in range(351))
    assert validate_code_hygiene("src/suite/policies/test_rigor_policy.py", body_350, is_new_file=True) == []
    hyg_viols = validate_code_hygiene("src/suite/policies/test_rigor_policy.py", body_352, is_new_file=True)
    assert any("350" in v for v in hyg_viols)
    test_352 = "def test_ok():\n    assert 1 + 1 == 2\n" + "\n".join("# pad" for _ in range(350))
    test_501 = "def test_ok():\n    assert 1 + 1 == 2\n" + "\n".join("# pad" for _ in range(499))
    assert validate_code_hygiene("tests/test_rigor_policy.py", test_352, is_new_file=True) == []
    assert any("500" in v for v in validate_code_hygiene("tests/test_rigor_policy.py", test_501, is_new_file=True))

    assert exceeds_substantial_change_threshold({"src/suite/policies/test_rigor_policy.py": 35}) is True
    assert exceeds_substantial_change_threshold({"src/suite/policies/test_rigor_policy.py": 29}) is False
    assert exceeds_substantial_change_threshold({"tests/test_rigor_policy.py": 50}) is False
    assert is_sensitive_production_path("src/auth/test_security_policy.py") is True
    assert is_sensitive_production_path("src/auth/conftest.py") is False
    assert is_sensitive_production_path("auth/test_login.py") is False

    ws = tmp_path / "cross_ws"
    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    prod, src_conf, tfile = ws / "src" / "pkg" / "test_rigor_policy.py", ws / "src" / "conftest.py", ws / "tests" / "test_pkg_rigor.py"
    prod_src = "# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n"
    tfile_src = "from pkg.test_rigor_policy import calc\ndef test_calc():\n    assert calc(2) == 3\n"
    prod.write_text(prod_src, encoding="utf-8")
    src_conf.write_text("# non-test helper in src\n", encoding="utf-8")
    tfile.write_text(tfile_src, encoding="utf-8")

    tmap = _collect_workspace_test_map(ws)
    assert tfile in tmap and prod not in tmap and src_conf not in tmap
    entries, sel_tests, disc_paths = _collect_relevant_test_entries(prod, ws, ["pytest"])
    assert disc_paths == ["tests/test_pkg_rigor.py"] and "tests/test_pkg_rigor.py" in sel_tests
    assert all("test_rigor_policy.py" not in k and "src/conftest.py" not in k for k, _ in entries)

    cov_argvs: list[list[str]] = []
    def _cov_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        cov_argvs.append(list(argv))
        (Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "cov_out" / "diff_cov_1_1.json").write_text(
            json.dumps({"src/pkg/test_rigor_policy.py": [2, 3]}), encoding="utf-8"
        )
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")
    cov = measure_python_diff_coverage(
        ws, {"src/pkg/test_rigor_policy.py": {2, 3}},
        {"tests/test_pkg_rigor.py": tfile_src, "src/pkg/test_rigor_policy.py": prod_src, "src/conftest.py": "# x\n"},
        {"tests/test_pkg_rigor.py": tfile, "src/pkg/test_rigor_policy.py": prod, "src/conftest.py": src_conf},
        py_exe=sys.executable, runner=_cov_runner,
    )
    assert cov["ok"] is True and cov["available"] is True and cov["covered_lines"] == 2 and cov["total_lines"] == 2
    assert any("test_pkg_rigor.py" in a for a in cov_argvs[0])
    assert not any("test_rigor_policy.py" in a or "conftest.py" in a for a in cov_argvs[0])

    mutated_snaps: list[str] = []
    def _fake_run_silent(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        py_path = str((kw.get("env") or {}).get("PYTHONPATH", ""))
        mut_file = (Path(py_path.split(os.pathsep)[0]) / "_mut_target.py") if py_path else None
        if mut_file is not None and mut_file.is_file():
            mutated_snaps.append(mut_file.read_text(encoding="utf-8"))
            return subprocess.CompletedProcess(argv, 1, stdout="1 failed", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "error": ""})
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "ok", "error": ""})
    monkeypatch.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *_a, **_kw: {"src/pkg/test_rigor_policy.py": {3}})
    monkeypatch.setattr(vsa, "measure_python_diff_coverage", lambda *_a, **_kw: cov)
    monkeypatch.setattr(mra, "_lookup_mutation_cache", lambda _k: None)
    monkeypatch.setattr(mra, "_store_mutation_cache", lambda *_a: None)
    monkeypatch.setattr(vsa, "run_silent", _fake_run_silent)
    ver = execute_full_workspace_verification(str(ws), [str(prod)], [str(prod)], max_auto_mutants=4)
    assert ver["ok"] is True and ver["mutants_survived"] == 0
    assert mutated_snaps and any("return x - 1" in snap for snap in mutated_snaps)


def test_r4_high1_workspace_under_tests_ancestor_excludes_src(tmp_path: Path) -> None:
    ws = tmp_path / "tests" / "repo_under_tests"
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    src_app, src_other, src_conf = ws / "src" / "app.py", ws / "src" / "other.py", ws / "src" / "conftest.py"
    test_app = ws / "tests" / "test_app.py"
    src_app.write_text("# Role: service\ndef run() -> int:\n    return 7\n", encoding="utf-8")
    src_other.write_text("# Role: service\nfrom app import run\ndef call_run() -> int:\n    return run()\n", encoding="utf-8")
    src_conf.write_text("# non-test conftest\n", encoding="utf-8")
    test_app.write_text("def test_other() -> None:\n    assert 2 + 2 == 4\n", encoding="utf-8")

    tmap = _collect_workspace_test_map(ws)
    assert set(tmap.keys()) == {test_app}
    rel_map = {p.resolve().relative_to(ws.resolve()).as_posix(): txt for p, txt in tmap.items()}
    assert find_untested_modules_ast(["src/app.py"], rel_map) == ["app.py"]

    root_conf, tests_conf = ws / "conftest.py", ws / "tests" / "conftest.py"
    root_conf.write_text("# root conf\n", encoding="utf-8")
    tests_conf.write_text("# tests conf\n", encoding="utf-8")
    test_app.write_text("from app import run\ndef test_app() -> None:\n    assert run() == 7\n", encoding="utf-8")
    tmap2 = _collect_workspace_test_map(ws)
    assert set(tmap2.keys()) == {root_conf, tests_conf, test_app}
    rel_map2 = {p.resolve().relative_to(ws.resolve()).as_posix(): txt for p, txt in tmap2.items()}
    assert find_untested_modules_ast(["src/app.py"], rel_map2) == []


def test_r4_high2_mutation_runner_python_args_and_wrapper_validation() -> None:
    rejected = (
        "python evil.py -m pytest", "uv run python evil.py -m pytest", "poetry run python /tmp/evil.py -m pytest",
        "python -W ignore evil.py -m pytest", "python /tmp/dev.py check", "python ../tools/dev.py check",
        "python tools/dev.py doctor", "./uv run pytest", "sub/poetry run pytest",
        "python -W", "python -m", "python C:tools/dev.py check", "python tools/dev.py",
    )
    for bad in rejected:
        with pytest.raises(ValueError):
            parse_safe_test_argv(bad, python_resolver=lambda: "/safe/py")

    accepted = (
        ("python -B -W ignore -X utf8 tools/dev.py check", ["/safe/py", "-B", "-W", "ignore", "-X", "utf8", "tools/dev.py", "check"]),
        ("python -B ./tools/dev.py check", ["/safe/py", "-B", "./tools/dev.py", "check"]),
        ("python -B -m pytest", ["/safe/py", "-B", "-m", "pytest"]),
        ("uv run python -B -m unittest", ["uv", "run", "/safe/py", "-B", "-m", "unittest"]),
    )
    for cmd, expected in accepted:
        assert parse_safe_test_argv(cmd, python_resolver=lambda: "/safe/py") == expected
    assert mra._validate_python_args(["python", "-Wignore", "-Xutf8", "-m", "pytest"]) is None


def test_r4_medium1_and_medium2_git_diff_monorepo_rebase_and_decoy_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "mono"
    (repo / ".git").mkdir(parents=True)
    ws_api, ws_other = repo / "packages" / "api", repo / "packages" / "other"
    (ws_api / "src").mkdir(parents=True)
    (ws_other / "src").mkdir(parents=True)
    (ws_api / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (ws_other / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
    diff_out = (
        "diff --git a/packages/api/src/a.py b/packages/api/src/a.py\n"
        "+++ b/packages/api/src/a.py\n@@ -0,0 +4,2 @@\n+a = 1\n+b = 2\n"
        "diff --git a/packages/other/src/b.py b/packages/other/src/b.py\n"
        "+++ b/packages/other/src/b.py\n@@ -0,0 +10,1 @@\n+c = 3\n"
    )
    def _git_runner(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout=(diff_out if "diff" in argv else ""), stderr="")
    assert measure_changed_line_numbers_by_file(ws_api, runner=_git_runner) == {"src/a.py": {4, 5}}
    assert measure_changed_line_numbers_by_file(ws_api, ["src/a.py"], runner=_git_runner) == {"src/a.py": {4, 5}}
    assert measure_changed_line_numbers_by_file(ws_api, ["packages/api/src/a.py"], runner=_git_runner) == {"src/a.py": {4, 5}}

    which_calls, san_calls, exec_calls = [], [], []
    def _fake_git_run(argv: list[str], *, cwd: str, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        exec_calls.append((list(argv), env["PATH"]))
        return subprocess.CompletedProcess(argv, 0, stdout="diff-ok", stderr="")
    monkeypatch.setattr(gds, "run_silent", _fake_git_run)
    monkeypatch.setattr(gds, "which_without_cwd", lambda name, extra_exclude_dirs=(): (which_calls.append((name, extra_exclude_dirs)), "/usr/bin/git")[1])
    monkeypatch.setattr(gds, "sanitize_env_path", lambda cwd: (san_calls.append(cwd), "/safe/path")[1])
    ok, out = gds._run_git(gds.run_silent, ["git", "diff"], repo, 5.0)
    assert ok is True and out == "diff-ok"
    assert which_calls == [("git", (repo,))] and san_calls == [repo]
    assert exec_calls == [(["/usr/bin/git", "diff"], "/safe/path")]

    (repo / "git").write_text("decoy", encoding="utf-8")
    (repo / "git.exe").write_text("decoy", encoding="utf-8")
    exec_calls.clear()
    monkeypatch.setattr(gds, "which_without_cwd", lambda name, extra_exclude_dirs=(): None)
    ok_decoy, out_decoy = gds._run_git(gds.run_silent, ["git", "diff"], repo, 5.0)
    assert ok_decoy is False and out_decoy == "" and exec_calls == []


def test_r5_conftest_nested_abs_path_gates_and_monitoring_tool_order(tmp_path: Path) -> None:
    assert is_test_module_path("e2e/conftest.py") is True
    assert is_test_module_path("packages/api/conftest.py") is True
    assert is_test_module_path("e2e/conftest.py", include_conftest=False) is False
    assert is_test_module_path("src/conftest.py") is False
    assert is_test_module_path("tests/conftest.py", include_conftest=False) is True
    assert is_test_code_file("conftest.py") is False
    assert is_test_path("packages/api/conftest.py") is True
    skip_fix = "import pytest\n@pytest.fixture(autouse=True)\ndef b():\n    pytest.skip('x')\n"
    assert validate_code_hygiene("e2e/conftest.py", skip_fix, is_new_file=True) != []
    abs_gate = check_file_gates(str(tmp_path / "conftest.py"), content="import pytest\ndef f():\n    pytest.skip('x')\n", is_new_file=True)
    assert abs_gate["ok"] is False and any("pytest.skip" in v for v in abs_gate["violations"])
    sc = build_diff_cov_sitecustomize({"a.py": "a.py"}, tmp_path / "out")
    assert "(5, 4, 3, 2, _mon.PROFILER_ID, _mon.COVERAGE_ID)" in sc


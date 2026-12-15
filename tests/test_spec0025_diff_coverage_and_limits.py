# Role: adapter
"""Testes TDD da Spec 0025 (c1, c4, c5): limites 350L/500L, git diff -U0, mutação diff-scoped e diff-coverage."""

from __future__ import annotations

import json, os, shutil, subprocess, sys, types
from pathlib import Path
from typing import Any
import pytest
from suite.adapters import diff_coverage_adapter as dca, mutation_runner_adapter as mra, verification_state_adapter as vsa
from suite.adapters.diff_coverage_adapter import build_diff_cov_sitecustomize, measure_python_diff_coverage
from suite.adapters.git_diff_stats_adapter import measure_changed_line_numbers_by_file
from suite.adapters.mutation_runner_adapter import _ensure_pytest_failfast, _has_explicit_pytest_target, parse_safe_test_argv, resolve_execution_cwd, run_isolated_mutation_trial
from suite.adapters.telemetry_sqlite_adapter import scan_project_telemetry, verify_telemetry_server
from suite.adapters.verification_state_adapter import execute_full_workspace_verification, inspect_git_modified_code_files
from suite.policies.code_hygiene_policy import is_test_code_file, validate_code_hygiene
from suite.policies.gate_telemetry_policy import classify_gate_block
from suite.policies.python_ast_guard import validate_python_ast_guard

def _lines_py(header: str, total: int) -> str:
    return header + "\n" + "\n".join(f"X_{i} = {i}" for i in range(total - 1)) + "\n"
@pytest.fixture(scope="module")
def spec0025_git_tpl(tmp_path_factory: pytest.TempPathFactory, template_git_repo: Path) -> Path:
    repo = tmp_path_factory.mktemp("spec0025_git_tpl") / "ws"
    shutil.copytree(template_git_repo, repo)
    for d in ("src/pkg", "tests"):
        (repo / d).mkdir(parents=True, exist_ok=True)
    files = {
        "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n', "src/pkg/__init__.py": "",
        "src/calc.py": "# Role: service\ndef a():\n    return 1\ndef b():\n    return 2\n",
        "src/pkg/billing_service.py": "# Role: service\ndef legacy_untested(x: int) -> bool:\n    return x >= 999\n\ndef apply_fee(total: int) -> bool:\n    return total > 10\n",
        "tests/test_billing.py": "from pkg.billing_service import apply_fee\ndef test_fee() -> None:\n    assert apply_fee(20) is True\n",
        "src/pkg/router_service.py": "# Role: service\ndef base() -> int:\n    return 1\n",
        "tests/test_router.py": "from pkg.router_service import base\ndef test_base() -> None:\n    assert base() == 1\n",
    }
    for rel, txt in files.items():
        (repo / rel).write_text(txt, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed spec0025"], cwd=str(repo), check=True, capture_output=True)
    return repo
def _clone_tpl(tpl: Path, dst: Path) -> Path:
    shutil.copytree(tpl, dst)
    return dst
def test_c1_line_limits_350_500_hygiene_telemetry_and_guard_edges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert validate_code_hygiene("src/m.py", _lines_py("# Role: policy", 350), is_new_file=True) == []
    assert any("350" in e for e in validate_code_hygiene("src/m.py", _lines_py("# Role: policy", 351), is_new_file=True))
    hdr = "def test_ok():\n    v = 1\n    assert v == 1"
    t500, t501, t505, t510 = _lines_py(hdr, 498), _lines_py(hdr, 499), _lines_py(hdr, 503), _lines_py(hdr, 508)
    assert len(t500.splitlines()) == 500 and validate_code_hygiene("tests/test_lim.py", t500, is_new_file=True) == []
    assert len(t501.splitlines()) == 501 and any("500" in e for e in validate_code_hygiene("tests/test_lim.py", t501, is_new_file=True))
    assert any("500" in e for e in validate_code_hygiene("tests/test_lim.py", t510, is_new_file=False, existing_content=t505))
    assert validate_code_hygiene("tests/test_lim.py", t505, is_new_file=False, existing_content=t510) == []
    assert is_test_code_file("") is False and is_test_code_file("tests/readme.md") is False
    assert is_test_code_file("node_modules/tests/test_a.py") is False and is_test_code_file("src/a.py") is False
    assert is_test_code_file("test_a.py") is True and is_test_code_file("a_test.py") is True
    assert is_test_code_file("a.test.ts") is True and is_test_code_file("a.spec.ts") is True
    assert validate_python_ast_guard("tests/conftest.py", "import pytest\n@pytest.fixture(autouse=True)\ndef f():\n    pytest.skip('x')\n") != []
    assert validate_python_ast_guard("src/conftest.py", "# Role: adapter\ndef f():\n    try:\n        return 1\n    except Exception:\n        pass\n") != [] and validate_python_ast_guard("tests/conftest.py", Path(__file__).with_name("conftest.py").read_text(encoding="utf-8")) == []
    assert validate_python_ast_guard("tests/helper_case.py", "def test_t():\n    assert True\n") != []
    assert validate_python_ast_guard("test_root.py", "def test_t():\n    assert True\n") != []
    for msg in ("excedeu 350", "limite 500", "asserção tautológica", "asserções rasas", "over-mocking"):
        assert classify_gate_block("PreToolUse", msg)[1] == "code_hygiene_u7_ast", msg
    assert classify_gate_block("verify", "Diff-coverage insuficiente (50.0% < 80%)")[1] == "diff_coverage_low"
    monkeypatch.setattr("suite.adapters.telemetry_sqlite_adapter.run_silent", lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""))
    proj = tmp_path / "tel_proj"
    (proj / "mcp" / "telemetry_server").mkdir(parents=True)
    (proj / "mcp" / "telemetry_server" / "server.py").write_text("# Role: controller\nprint('ok')\n", encoding="utf-8")
    mod350 = proj / "mcp" / "telemetry_server" / "telemetry_ok.py"
    mod350.write_text(_lines_py("# Role: adapter", 350), encoding="utf-8")
    assert any(m["path"].endswith("telemetry_ok.py") and m["needs_slicing"] is False for m in scan_project_telemetry(proj)["telemetry_modules"])
    assert verify_telemetry_server(proj) == {"ok": True, "errors": []}
    mod350.write_text(_lines_py("# Role: adapter", 351), encoding="utf-8")
    assert any(m["path"].endswith("telemetry_ok.py") and m["needs_slicing"] is True for m in scan_project_telemetry(proj)["telemetry_modules"])
    ver_big = verify_telemetry_server(proj)
    assert ver_big["ok"] is False and any("350" in e for e in ver_big["errors"])
    root_str = str(Path(__file__).resolve().parent.parent)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from tools import dev as tools_dev
    froot = tmp_path / "dev_snap"
    for d in ("src", "tests", "other"):
        (froot / d).mkdir(parents=True)
    (froot / "src" / "a.py").write_text(_lines_py("# Role: policy", 350), encoding="utf-8")
    (froot / "tests" / "test_a.py").write_text(t500, encoding="utf-8")
    (froot / "other" / "x.py").write_text("X = 1\n", encoding="utf-8")
    with monkeypatch.context() as mc:
        mc.setattr(tools_dev, "ROOT", froot)
        snap = tools_dev._collect_repo_snapshot()
        assert len(snap["test_map"]) == 1 and any(k.endswith("tests/test_a.py") for k in snap["test_map"]) and tools_dev.check_line_limits(snap) == []
        (froot / "src" / "a.py").write_text(_lines_py("# Role: policy", 351), encoding="utf-8")
        (froot / "tests" / "test_a.py").write_text(t501, encoding="utf-8")
        assert len(tools_dev.check_line_limits()) == 2
def test_c4_git_diff_line_numbers_and_mutation_runner_propagation(spec0025_git_tpl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _clone_tpl(spec0025_git_tpl, tmp_path / "g1")
    src_dir, tracked = repo / "src", repo / "src" / "calc.py"
    tracked.write_text("# Role: service\ndef a():\n    return 10\ndef b():\n", encoding="utf-8")
    (src_dir / "fresh.py").write_text("# Role: policy\ndef k(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (src_dir / "notes.txt").write_text("ignorado\n", encoding="utf-8")
    all_diffs = measure_changed_line_numbers_by_file(repo)
    assert all_diffs["src/calc.py"] == {3} and all_diffs["src/fresh.py"] == {1, 2, 3}
    assert "src/notes.txt" not in all_diffs
    assert measure_changed_line_numbers_by_file("") == {} and measure_changed_line_numbers_by_file(tmp_path / "no_git") == {}
    assert resolve_execution_cwd(tracked).resolve() == repo.resolve()
    def _cached_runner(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "HEAD" in argv:
            return subprocess.CompletedProcess(argv, 128, stdout="", stderr="no HEAD")
        out = "--- a/src/calc.py\n+++ b/src/calc.py\n@@ -1,0 +2,2 @@\n+x = 1\n+y = 2\n--- a/src/other.py\n+++ b/src/other.py\n@@ -1,0 +5,1 @@\n+z = 3\n" if "--cached" in argv else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
    assert measure_changed_line_numbers_by_file(repo, runner=_cached_runner) == {"src/calc.py": {2, 3}, "src/other.py": {5}}
    assert measure_changed_line_numbers_by_file(repo, candidate_files=["src/calc.py"], runner=_cached_runner) == {"src/calc.py": {2, 3}}
    mws = tmp_path / "mut_runner_ws"
    (mws / "src").mkdir(parents=True)
    (mws / "tests").mkdir(parents=True)
    (mws / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    tgt = mws / "src" / "ops.py"
    tgt.write_text("# Role: policy\ndef f(x: int) -> int:\n    a = x + 1\n    b = x + 2\n    return a + b\n", encoding="utf-8")
    (mws / "tests" / "ops_test.py").write_text("from src.ops import f\ndef test_f():\n    assert f(1) == 5\n", encoding="utf-8")
    with monkeypatch.context() as mc:
        mc.setattr(mra, "resolve_repo_root", lambda _p: ("", ""))
        assert resolve_execution_cwd(tgt) == mws
    assert _has_explicit_pytest_target(["pytest", "-q", "tests/nao_existe.py"], mws) is True and _has_explicit_pytest_target(["pytest", "-k", "foo.py"], mws) is False and _has_explicit_pytest_target(["pytest", "-k=foo", "tests/nao_existe.py"], mws) is True
    assert _ensure_pytest_failfast(["python", "-m", "unittest"]) == ["python", "-m", "unittest"]
    ff = _ensure_pytest_failfast(["pytest", "-q"])
    assert "-x" in ff and "no:cacheprovider" in ff and "--assert=plain" in ff and _ensure_pytest_failfast(["pytest", "-x"]).count("-x") == 1
    assert _ensure_pytest_failfast(["pytest", "--assert=rewrite"]).count("--assert=plain") == 0 and "--assert=rewrite" in _ensure_pytest_failfast(["pytest", "--assert=rewrite"])
    with pytest.raises(ValueError):
        parse_safe_test_argv("cargo build")
    with pytest.raises(ValueError):
        parse_safe_test_argv("pytest; echo evil")
    seen: list[tuple[list[str], str]] = []
    def _fake_mut(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen.append((list(argv), env.get("PATH", "")))
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="failed")
    res = run_isolated_mutation_trial(str(tgt), f'"{sys.executable}" -m pytest', max_mutants=6, cwd_override=mws, use_cache=False, runner=_fake_mut, target_lines={3})
    assert res["success"] is True and res["mutants_tested"] == 1 and res["killed"] == 1
    assert any("ops_test.py" in tok for tok in seen[0][0]) and "--assert=plain" in seen[0][0]
    assert str(mws.resolve()).casefold() not in seen[0][1].casefold()
    assert len(seen) == 1 and "src/calc.py" in all_diffs and "src/fresh.py" in all_diffs
def _exec_inproc(argv: list[str], env: dict[str, str], mod_name: str, src_path: Path, tst: Path, fn_name: str, *, trace: bool = False) -> subprocess.CompletedProcess[str]:
    tmp_root, sc_ns = Path(env["PYTHONPATH"].split(os.pathsep)[0]), {}
    if trace: exec(compile((tmp_root / "sitecustomize.py").read_text(encoding="utf-8").replace('getattr(sys, "monitoring", None)', "None"), "sitecustomize.py", "exec"), sc_ns)
    prev = {k: sys.modules.get(k) for k in ("pkg", mod_name)}
    try:
        mod_ns: dict[str, Any] = {}; exec(compile(src_path.read_text(encoding="utf-8"), str(src_path.resolve()), "exec"), mod_ns)
        m = types.ModuleType(mod_name); m.__dict__.update(mod_ns); sys.modules["pkg"], sys.modules[mod_name] = types.ModuleType("pkg"), m
        t_ns: dict[str, Any] = {}; exec(compile(tst.read_text(encoding="utf-8"), str(tst), "exec"), t_ns); t_ns[fn_name]()
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")
    except AssertionError: return subprocess.CompletedProcess(argv, 1, stdout="1 failed", stderr="AssertionError")
    finally:
        if trace and "_flush" in sc_ns: sc_ns["_flush"]()
        for k, v in prev.items(): sys.modules.pop(k, None) if v is None else sys.modules.__setitem__(k, v)
def test_c4_e2e_diff_scoped_mutation_on_service_role_in_git_repo(spec0025_git_tpl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _clone_tpl(spec0025_git_tpl, tmp_path / "g2"); svc, tst = repo / "src" / "pkg" / "billing_service.py", repo / "tests" / "test_billing.py"
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "error": ""}); monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "smoke", "error": ""})
    monkeypatch.setattr(vsa, "measure_python_diff_coverage", lambda *_a, **_kw: {"ok": True, "available": False, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 0, "total_lines": 0, "uncovered_by_file": {}})
    with monkeypatch.context() as mc:
        mc.setattr(vsa, "_run_plain_tests_subproc", lambda *_a, **_kw: subprocess.CompletedProcess(["py"], 1, stdout="1 failed", stderr="boom"))
        fail_suite = execute_full_workspace_verification(str(repo), [str(svc)], [])
    assert fail_suite["ok"] is False and "1 failed\nboom" in fail_suite["error"]
    monkeypatch.setattr(vsa, "_run_plain_tests_subproc", lambda *_a, **_kw: subprocess.CompletedProcess(["py"], 0, stdout="1 passed", stderr=""))
    with monkeypatch.context() as mc:
        mc.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *_a, **_kw: {})
        mc.setattr(vsa, "execute_mutation_trial", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("sem mutação")))
        no_diff = execute_full_workspace_verification(str(repo), [str(svc)], [])
    assert no_diff["ok"] is True and no_diff["mutants_survived"] == 0
    svc.write_text("# Role: service\ndef legacy_untested(x: int) -> bool:\n    return x >= 999\n\ndef apply_fee(total: int) -> bool:\n    return total >= 50\n", encoding="utf-8")
    real_diff = measure_changed_line_numbers_by_file(repo, [str(svc)])
    monkeypatch.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *_a, **_kw: dict(real_diff))
    active_fn, orig_exec_mut = ["test_fee_weak"], vsa.execute_mutation_trial
    def _real_subproc_mut(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        return _exec_inproc(argv, env, "pkg.billing_service", Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "_mut_target.py", tst, active_fn[0])
    monkeypatch.setattr(vsa, "execute_mutation_trial", lambda *a, **kw: orig_exec_mut(*a, **{**kw, "runner": _real_subproc_mut, "use_cache": False}))
    tst.write_text("from pkg.billing_service import apply_fee\ndef test_fee_weak() -> None:\n    assert apply_fee(100) is True\n", encoding="utf-8")
    weak = execute_full_workspace_verification(str(repo), [str(svc)], [], max_auto_mutants=2)
    assert weak["ok"] is False and weak["mutants_survived"] >= 1
    active_fn[0] = "test_fee_strong"
    tst.write_text("from pkg.billing_service import apply_fee\ndef test_fee_strong() -> None:\n    assert apply_fee(49) is False\n    assert apply_fee(50) is True\n    assert apply_fee(51) is True\n", encoding="utf-8")
    strong = execute_full_workspace_verification(str(repo), [str(svc)], [], max_auto_mutants=2)
    assert strong["ok"] is True and strong["mutants_survived"] == 0 and real_diff["src/pkg/billing_service.py"] == {6}
def test_c5_e2e_diff_coverage_blocks_below_80_and_passes_above_80(spec0025_git_tpl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _clone_tpl(spec0025_git_tpl, tmp_path / "g3"); mod, tst = repo / "src" / "pkg" / "router_service.py", repo / "tests" / "test_router.py"
    mod.write_text("# Role: service\ndef base() -> int:\n    return 1\ndef route(code: str) -> str:\n    if code == 'a':\n        return 'alpha'\n    if code == 'b':\n        return 'beta'\n    if code == 'c':\n        return 'gamma'\n    return 'other'\n", encoding="utf-8")
    real_diff = measure_changed_line_numbers_by_file(repo, [str(mod)])
    monkeypatch.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *_a, **_kw: dict(real_diff))
    monkeypatch.setattr(vsa, "_run_plain_tests_subproc", lambda *_a, **_kw: subprocess.CompletedProcess(["py"], 0, stdout="1 passed", stderr=""))
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "error": ""}); monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "smoke", "error": ""})
    active_fn, seen_pytest = ["test_p"], []
    def _real_cov_subproc(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen_pytest.append(list(argv))
        return _exec_inproc(argv, env, "pkg.router_service", mod, tst, active_fn[0], trace=True)
    monkeypatch.setattr(dca, "run_silent", _real_cov_subproc)
    tst.write_text("from pkg.router_service import base, route\ndef test_p() -> None:\n    assert base() == 1\n    assert route('a') == 'alpha'\n", encoding="utf-8")
    low = execute_full_workspace_verification(str(repo), [str(mod)], [], max_auto_mutants=0)
    assert low["ok"] is False and "Diff-coverage insuficiente" in low["error"]
    assert "router_service.py:[" in low["error"]
    assert not list(repo.rglob(".coverage*"))
    active_fn[0] = "test_f"
    tst.write_text("from pkg.router_service import base, route\ndef test_f() -> None:\n    assert base() == 1\n    assert route('a') == 'alpha'\n    assert route('b') == 'beta'\n    assert route('c') == 'gamma'\n    assert route('z') == 'other'\n", encoding="utf-8")
    ok_res = execute_full_workspace_verification(str(repo), [str(mod)], [], max_auto_mutants=0)
    assert ok_res["ok"] is True and any("-m" in a and "pytest" in a for a in seen_pytest)
    assert ok_res["diff_coverage"]["available"] is True and ok_res["diff_coverage"]["ok"] is True
    assert not list(repo.rglob(".coverage*"))
    assert inspect_git_modified_code_files(repo / "inexistente") == []

def test_c5_diff_coverage_security_settrace_fallback_and_degradation(tmp_path: Path) -> None:
    ws = tmp_path / "cov_sec_ws"; (ws / "src").mkdir(parents=True); (ws / "tests").mkdir(parents=True)
    target, tfile = ws / "src" / "calc_policy.py", ws / "tests" / "test_calc.py"
    target.write_text("# Role: policy\ndef calc(x: int) -> int:\n    y = x + 1\n    return y * 2\n", encoding="utf-8")
    tsrc = "from src.calc_policy import calc\ndef test_calc():\n    assert calc(2) == 6\n"; tfile.write_text(tsrc, encoding="utf-8")
    decoy = ws / "python.exe"; decoy.write_text("", encoding="utf-8")
    blocked = measure_python_diff_coverage(ws, {"src/calc_policy.py": {3, 4}}, {"tests/test_calc.py": tsrc, "tests/ghost.py": tsrc}, {"tests/test_calc.py": tfile}, py_exe=str(decoy))
    assert blocked["ok"] is False and blocked["available"] is False and "error" in blocked
    outside, link = tmp_path / "outside.py", ws / "src" / "link_policy.py"
    outside.write_text("# Role: policy\ndef out() -> int:\n    return 1\n", encoding="utf-8")
    try: os.symlink(str(outside), str(link))
    except OSError: link = ws / "src" / "missing.py"
    graceful = measure_python_diff_coverage(ws, {"../outside.py": {2}, "src/../src/calc_policy.py": {3}, "./": {1}, "src/link_policy.py": {2}, "": {1}}, {"tests/test_calc.py": tsrc}, {"tests/test_calc.py": tfile}, py_exe=sys.executable)
    assert graceful["ok"] is True and graceful["available"] is False

    def _json_runner(payload: str):
        def _run(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
            if payload:
                (Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "diff_cov.json").write_text(payload, encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return _run
    parsed = measure_python_diff_coverage(ws, {"src/calc_policy.py": {3, 4}}, {"tests/test_calc.py": tsrc, "tests/ghost.py": tsrc}, {"tests/test_calc.py": tfile}, py_exe=sys.executable, runner=_json_runner(json.dumps({"src/calc_policy.py": [True, False, 0, -1, 3, 4]})))
    assert parsed["ok"] is True and parsed["available"] is True and parsed["covered_lines"] == 2
    for bad in ("", "{invalid", "[1,2]"):
        bad_res = measure_python_diff_coverage(ws, {"src/calc_policy.py": {3}}, {"tests/test_calc.py": tsrc}, {"tests/test_calc.py": tfile}, py_exe=sys.executable, runner=_json_runner(bad))
        assert bad_res["ok"] is True and bad_res["available"] is False
    degraded = measure_python_diff_coverage(ws, {"src/calc_policy.py": {3}}, {"tests/test_calc.py": tsrc}, {"tests/test_calc.py": tfile}, py_exe=sys.executable, runner=lambda *_a, **_kw: (_ for _ in ()).throw(OSError("boom")))
    assert degraded["ok"] is True and degraded["available"] is False
    out_json = tmp_path / "settrace_out.json"
    sc_src = build_diff_cov_sitecustomize({"": "ignored.py", "k": "", str(target.resolve()): "src/calc_policy.py"}, out_json)
    assert "ignored.py" not in sc_src and "'k':" not in sc_src
    ns: dict[str, Any] = {}
    exec(compile(sc_src.replace('getattr(sys, "monitoring", None)', "None"), "sitecustomize.py", "exec"), ns)
    try:
        mod_ns: dict[str, Any] = {}
        exec(compile(target.read_text(encoding="utf-8"), str(target.resolve()), "exec"), mod_ns)
        assert mod_ns["calc"](2) == 6
    finally:
        ns["_flush"]()
    hits = json.loads(out_json.read_text(encoding="utf-8"))
    assert 3 in hits["src/calc_policy.py"] and 4 in hits["src/calc_policy.py"]

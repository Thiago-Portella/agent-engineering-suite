# Role: adapter
"""Regressões R3 da Spec 0025: rigor AST 0-mock/OR, wrappers de mutação, flags Git, venv/fakes e cache v2."""

from __future__ import annotations

import ast, hashlib, json, os, subprocess, sys
from pathlib import Path
from typing import Any
import pytest

from suite.adapters import verification_state_adapter as vsa
from suite.adapters.diff_coverage_adapter import measure_python_diff_coverage
from suite.adapters.git_diff_stats_adapter import measure_changed_line_numbers_by_file, measure_changed_lines_by_file
from suite.adapters.mutation_runner_adapter import parse_safe_test_argv, run_isolated_mutation_trial
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.adapters.verification_state_adapter import _collect_workspace_test_map, execute_full_workspace_verification
from suite.policies.mutation_scope_policy import _extract_import_module_name, compute_mutation_cache_key, find_untested_modules_ast as scope_untested
from suite.policies.python_ast_guard import validate_python_ast_guard
from suite.policies.test_rigor_policy import extract_executable_lines


def test_r3_rigor_zero_mock_or_weak_and_try_executable_lines() -> None:
    zero_mock_combined = (
        "def test_domain_attrs(tracker, state, spy):\n"
        "    assert tracker.call_count == 3\n"
        "    assert state.called is True\n"
        "    assert spy.call_args == ('x',)\n"
    )
    zero_mock_mixed = (
        "def test_domain_with_non_none(tracker, res):\n"
        "    assert tracker.call_count == 3\n"
        "    assert res is not None\n"
    )
    for snippet in (
        zero_mock_combined,
        zero_mock_mixed,
        "def test_only_count(tracker):\n    assert tracker.call_count == 3\n",
        "def test_only_called(state):\n    assert state.called is True\n",
        "def test_only_args(spy):\n    assert spy.call_args == ('x',)\n",
        "def test_non_len_ge_zero(f, x):\n    assert f(x) >= 0\n",
        "def test_non_patch_call(cfg, mod):\n    cfg.bind(mod, 'fn')\n    assert mod.fn() == 1\n",
    ):
        assert validate_python_ast_guard("tests/test_domain.py", snippet) == [], snippet

    mock_or_real = "from unittest.mock import MagicMock\ndef test_or_real(out):\n    m = MagicMock()\n    assert m.called or out == 42\n"
    assert validate_python_ast_guard("tests/test_mock_or_real.py", mock_or_real) == []

    shallow_or = "def test_shallow_or(res):\n    assert res is not None or isinstance(res, dict)\n"
    hybrid_or = "from unittest.mock import MagicMock\ndef test_hybrid_or(res):\n    m = MagicMock()\n    assert res is not None or m.called\n"
    meta_or = "from unittest.mock import MagicMock\ndef test_meta_or():\n    m = MagicMock()\n    assert m.called or m.call_count == 1\n"
    assert any("rasas" in e for e in validate_python_ast_guard("tests/test_s.py", shallow_or))
    assert any("rasas ou metadados" in e for e in validate_python_ast_guard("tests/test_h.py", hybrid_or))
    assert any("metadados de mock" in e for e in validate_python_ast_guard("tests/test_m.py", meta_or))

    lines = extract_executable_lines("try:\n    x = 1\nexcept ValueError:\n    x = 2\n")
    assert 1 not in lines and {2, 3, 4}.issubset(lines) and lines == {2, 3, 4}


def test_r3_mutation_runner_wrappers_subcmd_and_decoy_guard(tmp_path: Path) -> None:
    bad_cmds = (
        "uv;echo run pytest", "poetry$x run pytest", "/tmp/$x/uv run pytest", "bad;dir/poetry run pytest",
        "uv run ./python.exe -m pytest", "poetry run sub/python -m pytest",
        "uv run python -c print(1)", "uv run python script.py", "uv run", "cargo", "cargo build",
    )
    for bad_cmd in bad_cmds:
        with pytest.raises(ValueError):
            parse_safe_test_argv(bad_cmd, python_resolver=lambda: "/safe/py")

    uv_bare = parse_safe_test_argv("uv run python -m pytest", python_resolver=lambda: "/safe/py")
    poetry_bare = parse_safe_test_argv("poetry run python3 -m pytest", python_resolver=lambda: "/safe/py3")
    uv_abs = parse_safe_test_argv(f'uv run "{sys.executable}" -m pytest', python_resolver=lambda: "/unused/py")
    assert uv_bare == ["uv", "run", "/safe/py", "-m", "pytest"]
    assert poetry_bare == ["poetry", "run", "/safe/py3", "-m", "pytest"]
    assert uv_abs == ["uv", "run", sys.executable, "-m", "pytest"]
    assert parse_safe_test_argv("uv run pytest") == ["uv", "run", "pytest"]
    assert parse_safe_test_argv("cargo test") == ["cargo", "test"]
    assert parse_safe_test_argv("npm test") == ["npm", "test"]

    ws = tmp_path / "wrap_ws"
    (ws / "src").mkdir(parents=True)
    tgt = ws / "src" / "ops_policy.py"
    tgt.write_text("# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    decoy = ws / "python.exe"
    decoy.write_text("", encoding="utf-8")

    for wrapper in ("uv", "poetry"):
        cmd = f'{wrapper} run "{decoy}" -m pytest'
        for eff_runner in (None, run_silent):
            blocked = run_isolated_mutation_trial(str(tgt), cmd, max_mutants=2, cwd_override=ws, use_cache=False, runner=eff_runner)
            assert blocked["success"] is False
            assert "python.exe" in str(blocked.get("error", "")).lower()


def test_r3_git_diff_stats_enforces_no_ext_diff_no_textconv_no_color(tmp_path: Path) -> None:
    repo = tmp_path / "git_flags_ws"
    (repo / ".git").mkdir(parents=True)
    seen: list[list[str]] = []

    def _ok_runner(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def _cached_runner(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 128 if "HEAD" in argv else 0, stdout="", stderr="")

    for fn in (_ok_runner, _cached_runner):
        measure_changed_lines_by_file(repo, runner=fn)
        measure_changed_line_numbers_by_file(repo, runner=fn)

    diff_argvs = [argv for argv in seen if "diff" in argv]
    assert len(diff_argvs) == 6
    for argv in diff_argvs:
        assert "--no-ext-diff" in argv and "--no-textconv" in argv and "--no-color" in argv


def test_r3_vsa_and_diff_cov_skip_venv_symlink_fakes_and_respect_conftest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "iso_ws"
    for sub in ("src", "tests", "venv"):
        (ws / sub).mkdir(parents=True)
    mod = ws / "src" / "calc_policy.py"
    mod.write_text("# Role: policy\ndef dbl(x: int) -> int:\n    y = x + 1\n    return y * 2\n", encoding="utf-8")
    t_real, t_fakes, t_conf = ws / "tests" / "test_real.py", ws / "tests" / "fakes.py", ws / "tests" / "conftest.py"
    real_src = "from calc_policy import dbl\ndef test_dbl():\n    assert dbl(2) == 6\n"
    fakes_src = "from calc_policy import dbl\ndef make_fake():\n    return dbl(1)\n"
    conf_hyp = "from hypothesis import settings\n"
    t_real.write_text(real_src, encoding="utf-8")
    t_fakes.write_text(fakes_src, encoding="utf-8")
    t_conf.write_text(conf_hyp, encoding="utf-8")
    (ws / "venv" / "test_ignored.py").write_text("def test_v():\n    assert 2 == 1 + 1\n", encoding="utf-8")

    outside = tmp_path / "outside_secret.py"
    outside.write_text("SECRET_OUTSIDE = 'must_never_be_read'\n", encoding="utf-8")
    esc_link = ws / "tests" / "test_escape.py"
    orig_resolve, orig_read = Path.resolve, Path.read_text
    try:
        os.symlink(str(outside), str(esc_link))
    except OSError:
        esc_link.write_text("SECRET_OUTSIDE = 'must_never_be_read'\n", encoding="utf-8")
        monkeypatch.setattr(Path, "resolve", lambda self, strict=False: outside if self.name == "test_escape.py" else orig_resolve(self, strict=strict))

    read_names: list[str] = []
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **kw: (read_names.append(self.name), orig_read(self, *a, **kw))[1])
    tmap = _collect_workspace_test_map(ws)
    assert t_real in tmap and t_fakes in tmap and t_conf in tmap
    assert (ws / "venv" / "test_ignored.py") not in tmap and esc_link not in tmap
    assert "test_ignored.py" not in read_names and "test_escape.py" not in read_names

    monkeypatch.setattr(Path, "read_text", orig_read)
    mut_calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "error": ""})
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "ok", "error": ""})
    monkeypatch.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *_a, **_kw: {"src/calc_policy.py": {3, 4}})
    monkeypatch.setattr(vsa, "measure_python_diff_coverage", lambda *_a, **_kw: {"ok": True, "available": True, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 2, "total_lines": 2, "uncovered_by_file": {}})
    monkeypatch.setattr(vsa, "run_silent", lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr=""))
    monkeypatch.setattr(vsa, "execute_mutation_trial", lambda _tf, tc, **kw: (mut_calls.append((tc, bool(kw.get("disable_plugin_autoload", True)))), {"success": True, "mutants_tested": 1, "killed": 1, "survived": []})[1])
    ver = execute_full_workspace_verification(str(ws), [str(mod)], [str(mod)], max_auto_mutants=2)
    assert ver["ok"] is True and len(mut_calls) == 1
    assert "test_real.py" in mut_calls[0][0] and "fakes.py" not in mut_calls[0][0] and "conftest.py" not in mut_calls[0][0]
    assert mut_calls[0][1] is False

    cov_calls: list[tuple[list[str], dict[str, str]]] = []
    def _cov_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        cov_calls.append((list(argv), dict(env)))
        (Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "cov_out" / "diff_cov_1_1.json").write_text(json.dumps({"src/calc_policy.py": [3, 4]}), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")
    rel_paths = {"tests/test_real.py": t_real, "tests/fakes.py": t_fakes, "tests/conftest.py": t_conf}
    cov_hyp = measure_python_diff_coverage(ws, {"src/calc_policy.py": {3, 4}}, {"tests/test_real.py": real_src, "tests/fakes.py": fakes_src, "tests/conftest.py": conf_hyp}, rel_paths, py_exe=sys.executable, runner=_cov_runner)
    assert cov_hyp["ok"] is True and cov_hyp["ratio"] == 1.0
    assert any("test_real.py" in a for a in cov_calls[0][0]) and not any("fakes.py" in a or "conftest.py" in a for a in cov_calls[0][0])
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD" not in cov_calls[0][1]
    measure_python_diff_coverage(ws, {"src/calc_policy.py": {3, 4}}, {"tests/test_real.py": real_src, "tests/fakes.py": fakes_src, "tests/conftest.py": "# plain\n"}, rel_paths, py_exe=sys.executable, runner=_cov_runner)
    assert cov_calls[1][1].get("PYTEST_DISABLE_PLUGIN_AUTOLOAD") == "1"


def test_r3_mutation_cache_key_uses_v2_prefix_and_differs_from_legacy_v1() -> None:
    entries = [("tests/test_real.py", "deadbeef")]
    key_plain = compute_mutation_cache_key("abc123", entries, 4, "pytest")
    key_lines = compute_mutation_cache_key("abc123", entries, 4, "pytest", target_lines={7, 3})
    exp_v2_plain = hashlib.sha256(b"v2|target:abc123|max:4|cmd:pytest|tests:tests/test_real.py=deadbeef;").hexdigest()
    exp_v1_plain = hashlib.sha256(b"v1|target:abc123|max:4|cmd:pytest|tests:tests/test_real.py=deadbeef;").hexdigest()
    exp_v2_lines = hashlib.sha256(b"v2|target:abc123|max:4|cmd:pytest|lines:3,7|tests:tests/test_real.py=deadbeef;").hexdigest()
    exp_v1_lines = hashlib.sha256(b"v1|target:abc123|max:4|cmd:pytest|lines:3,7|tests:tests/test_real.py=deadbeef;").hexdigest()
    assert key_plain == exp_v2_plain and key_plain != exp_v1_plain
    assert key_lines == exp_v2_lines and key_lines != exp_v1_lines and key_lines != key_plain
    assert scope_untested(["src/pkg/a.py"], {"t.py": "obj.other('pkg.a')"}) == ["src/pkg/a.py"]
    c_other, c_int = ast.parse("import_module('.a', other='pkg')").body[0], ast.parse("import_module('.a', package=123)").body[0]
    assert isinstance(c_other, ast.Expr) and isinstance(c_other.value, ast.Call) and _extract_import_module_name(c_other.value) == ".a"
    assert isinstance(c_int, ast.Expr) and isinstance(c_int.value, ast.Call) and _extract_import_module_name(c_int.value) == ".a"

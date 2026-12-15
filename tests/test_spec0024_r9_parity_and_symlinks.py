# Role: adapter
"""Regressões R9 da Spec 0024: Unicode/bareword quotes, rg/git flags, batch+JSON, PYTEST_VALUE_FLAGS, subárvore e symlinks."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import smoke_probe_adapter, verify_command_adapter
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe
from suite.adapters.static_analysis_adapter import _guard_static_executable
from suite.adapters.verify_command_adapter import _normalize_executable, guard_executable_not_in_workspace, which_without_cwd
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import PYTEST_VALUE_FLAGS


def _make_recorder() -> tuple[list[dict[str, Any]], Any]:
    calls: list[dict[str, Any]] = []

    def _rec(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env or {})})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    return calls, _rec


def _norm_key(p: Path) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def test_r9_unicode_quotes_dashes_nbsp_and_midtoken_quotes() -> None:
    # Arrange: smart quotes Unicode, travessões, NBSP e bareword quotes no meio de token.
    blocked = (
        'git status \u201c "; Set-Content pwned.txt hi #"',
        "git status \u2018 '; Set-Content pwned.txt hi #'",
        "bin/suite-cli status\u00a0--json",
        'rg x"; Set-Content pwned.txt hi #"',
        'git status x"> pwned.txt #"',
        'git status x"| Set-Content pwned.txt #"',
        r'.\bin\suite-cli.cmd status x"; Set-Content pwned.txt hi #"',
        'python -B src/suite/controllers/suite_cli.py review-verdict --workspace . --conv-id c1 '
        '--reviewer-role security-reviewer --verdict APPROVED --summary="a; Set-Content pwned.txt hi #"',
        "git status \u2013all",
        "git status \u2014stat",
        "git status \u2015help",
        "git status \u201dfoo\u201d",
    )

    # Act / Assert: vetores rejeitados e controles positivos preservados.
    for bad in blocked:
        assert is_safe_readonly_command(bad) is False, bad
    assert is_safe_readonly_command('pytest --tb="short" -q') is True
    assert is_safe_readonly_command(
        'python -B src/suite/controllers/suite_cli.py review-verdict --workspace . --conv-id c1 '
        '--reviewer-role security-reviewer --verdict APPROVED --summary "all checks green"'
    ) is True


def test_r9_rg_preprocessor_and_git_output_flags_blocked() -> None:
    # Arrange: flags perigosas de execução externa em rg e escrita em arquivo no git.
    blocked = (
        "rg --pre=powershell foo",
        "rg --pre-glob=* foo",
        "rg --config-env=X foo",
        "git diff --output=src/pwned.py",
        "git log --output pwn.txt",
        "rg --pre powershell foo",
        "rg --pre-glob * foo",
        "rg --config-env X foo",
        "git show --output=pwn.txt HEAD",
    )

    # Act / Assert
    for bad in blocked:
        assert is_safe_readonly_command(bad) is False, bad
    for good in ('rg "def is_safe" src', "git diff --stat", "git log -n 5"):
        assert is_safe_readonly_command(good) is True, good


def test_r9_batch_metachars_and_review_verdict_json_restored() -> None:
    # Arrange: metacaracteres batch não-citados ([%!^]) e [&|<>] com espaço; JSON restaurado em review-verdict.
    blocked = (
        r".\bin\suite-cli.cmd status %COMSPEC%",
        r".\bin\suite-cli.cmd status !PATH!",
        r".\bin\suite-cli.cmd status a^b",
        "npm test %TEMP%",
        r'.\bin\suite-cli.cmd status "a & echo>pwn.txt"',
        'npm test "a & calc"',
        r'.\bin\suite-cli.cmd status "a > pwn.txt"',
        r'.\bin\suite-cli.cmd status "a | calc"',
        "bin/suite-cli project query --workspace . --sql 'SELECT * FROM specs WHERE id > 1'",
    )
    allowed = (
        "bin/suite-cli review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer --verdict APPROVED "
        """--evidence-json '{"reachability":["a:1"],"orphans_checked":true}' """
        """--verifications-json '[{"kind":"criterion","target_id":"c1","note":""}]'""",
        'bin/suite-cli project query --workspace . --sql "SELECT * FROM specs WHERE id > 1"',
        r".\bin\suite-cli.cmd review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer --verdict APPROVED "
        """--evidence-json '{"reachability":["a:1"],"orphans_checked":true}' """
        """--verifications-json '[{"kind":"criterion","target_id":"c1","note":""}]'""",
    )

    # Act / Assert
    for bad in blocked:
        assert is_safe_readonly_command(bad) is False, bad
    for good in allowed:
        assert is_safe_readonly_command(good) is True, good


def test_r9_pytest_value_flags_parity_in_smoke_probe(tmp_path: Path) -> None:
    # Arrange: paridade cross-layer de PYTEST_VALUE_FLAGS e diretórios/arquivos homônimos no workspace.
    assert PYTEST_VALUE_FLAGS.issubset(smoke_probe_adapter._KNOWN_VALUE_FLAGS)
    ws = (tmp_path / "ws_pytest_flags").resolve()
    for folder in (ws / "tests", ws / "no", ws / "all", ws / "0.5"):
        folder.mkdir(parents=True)
    file_five, test_x, keep = ws / "5", ws / "tests" / "test_x.py", ws / "keep.txt"
    file_five.write_text("five\n", encoding="utf-8")
    test_x.write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    keep.write_text("intact\n", encoding="utf-8")
    calls, rec = _make_recorder()

    # Act / Assert: valores literais permanecem intocados e tests/test_x.py vira caminho absoluto em ws_root.
    cases = (
        ("pytest --capture no tests/test_x.py", "--capture", "no"),
        ("pytest --show-capture all tests/test_x.py", "--show-capture", "all"),
        ("pytest --durations 5 tests/test_x.py", "--durations", "5"),
        ("pytest --durations-min 0.5 tests/test_x.py", "--durations-min", "0.5"),
    )
    for cmd, flag, val in cases:
        res = execute_isolated_smoke_probe(ws, cmd_override=cmd, runner=rec)
        assert res["ok"] is True and res["executed"] is True, (cmd, res)
        assert calls[-1]["argv"][-3:] == [flag, val, str(test_x.resolve())], (cmd, calls[-1]["argv"])

    # Controle negativo (diretório posicional continua bloqueado) e non-clobber.
    res_dir = execute_isolated_smoke_probe(ws, cmd_override="pytest no", runner=rec)
    assert res_dir["ok"] is False and "diretório" in res_dir["error"].lower(), res_dir
    assert keep.read_text(encoding="utf-8") == "intact\n"
    assert file_five.read_text(encoding="utf-8") == "five\n"


def test_r9_smoke_subtree_shadowing_py_norm_and_relative_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange 1: decoy em subpasta ws_root/sub presente no PATH.
    ws, other_cwd = (tmp_path / "ws_smoke_sub").resolve(), (tmp_path / "other_cwd_r9").resolve()
    ws_sub = ws / "sub"
    ws_sub.mkdir(parents=True)
    other_cwd.mkdir(parents=True)
    decoy_go, keep = ws_sub / ("go.exe" if os.name == "nt" else "go"), ws / "keep.txt"
    decoy_go.write_text("decoy-go\n", encoding="utf-8")
    keep.write_text("intact\n", encoding="utf-8")
    if os.name != "nt":
        decoy_go.chmod(0o755)
    invoked: list[list[str]] = []

    def _spy_run_silent(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        invoked.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.chdir(other_cwd)
    monkeypatch.setenv("PATH", str(ws_sub))
    monkeypatch.setattr(smoke_probe_adapter, "run_silent", _spy_run_silent)

    # Act / Assert 1: smoke_probe bloqueia fail-closed sem acionar run_silent.
    res = execute_isolated_smoke_probe(ws, cmd_override="go version", runner=None)
    assert res["ok"] is False and res["executed"] is False, res
    assert "workspace/cwd" in res["error"].lower(), res
    assert invoked == []
    assert keep.read_text(encoding="utf-8") == "intact\n"

    # Act / Assert 2: "py" normaliza para resolve_real_python_executable().
    real_py = resolve_real_python_executable()
    assert _normalize_executable(["py", "app.py"]) == [real_py, "app.py"]
    assert _normalize_executable(["py.exe", "app.py"]) == [real_py, "app.py"]

    # Arrange / Act / Assert 3: entrada relativa ./sub no PATH é ignorada por which_without_cwd.
    rel_cwd, ext_bin = (tmp_path / "rel_cwd_r9").resolve(), (tmp_path / "ext_bin_r9").resolve()
    rel_sub = rel_cwd / "sub"
    rel_sub.mkdir(parents=True)
    ext_bin.mkdir(parents=True)
    tool_name = "r9fakebin.exe" if os.name == "nt" else "r9fakebin"
    for target in (rel_sub / tool_name, ext_bin / tool_name):
        target.write_text("bin\n", encoding="utf-8")
        if os.name != "nt":
            target.chmod(0o755)
    monkeypatch.chdir(rel_cwd)
    monkeypatch.setenv("PATH", os.pathsep.join(["./sub", r".\sub", "sub"]))
    assert which_without_cwd("r9fakebin") is None
    monkeypatch.setenv("PATH", os.pathsep.join(["./sub", str(ext_bin)]))
    found = which_without_cwd("r9fakebin")
    assert found is not None and Path(found).resolve() == (ext_bin / tool_name).resolve()


def test_r9_posix_symlinks_in_workspace_executable_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange: estrutura ws_root com node_modules/.bin/tsc, .venv/bin/ruff e binário malicioso irmão.
    ws, other_cwd = (tmp_path / "ws_symlinks").resolve(), (tmp_path / "cwd_symlinks").resolve()
    for folder in (ws / "node_modules" / ".bin", ws / "node_modules" / "typescript" / "bin", ws / ".venv" / "bin", other_cwd):
        folder.mkdir(parents=True)
    link_tsc, real_tsc = ws / "node_modules" / ".bin" / "tsc", ws / "node_modules" / "typescript" / "bin" / "tsc"
    evil_exe, venv_ruff, venv_py, untrusted_ruff = ws / "evil.exe", ws / ".venv" / "bin" / "ruff", ws / ".venv" / "bin" / "python", ws / "evil_ruff"
    for fpath in (link_tsc, real_tsc, evil_exe, venv_ruff, venv_py, untrusted_ruff):
        fpath.write_text("stub\n", encoding="utf-8")
    monkeypatch.chdir(other_cwd)
    orig_resolve = Path.resolve

    def _patch_resolve(mp: pytest.MonkeyPatch, overrides: dict[str, Path]) -> None:
        def _fake(self: Path, strict: bool = False) -> Path:
            return mapped if (mapped := overrides.get(_norm_key(self))) is not None else orig_resolve(self, strict=strict)

        mp.setattr(Path, "resolve", _fake)

    # Act / Assert 1: node_modules/.bin/tsc -> node_modules/typescript/bin/tsc aceito quando allow_node_bin=True.
    with monkeypatch.context() as mp:
        _patch_resolve(mp, {_norm_key(link_tsc): real_tsc})
        assert guard_executable_not_in_workspace(str(link_tsc), ws, allow_node_bin=True) is None
        assert _guard_static_executable(ws, ["tsc", "--noEmit"], [str(link_tsc), "--noEmit"]) is None
        assert guard_executable_not_in_workspace(str(link_tsc), ws, allow_node_bin=False) is not None

    # Act / Assert 2: node_modules/.bin/tsc -> ws_root/evil.exe (fora de node_modules) bloqueado.
    with monkeypatch.context() as mp:
        _patch_resolve(mp, {_norm_key(link_tsc): evil_exe})
        err_guard = guard_executable_not_in_workspace(str(link_tsc), ws, allow_node_bin=True)
        err_static = _guard_static_executable(ws, ["tsc", "--noEmit"], [str(link_tsc), "--noEmit"])
        assert isinstance(err_guard, str) and "bloqueado" in err_guard.lower()
        assert isinstance(err_static, str) and "bloqueado" in err_static.lower()

    # Act / Assert 3: ws_root/.venv/bin/ruff quando python confiável é symlink ws_root/.venv/bin/python -> /usr/bin/python3.
    posix_sys_py = Path("/usr/bin/python3")
    with monkeypatch.context() as mp:
        mp.setattr(verify_command_adapter, "resolve_real_python_executable", lambda: str(venv_py))
        _patch_resolve(mp, {_norm_key(venv_py): posix_sys_py})
        assert orig_resolve(venv_ruff).is_relative_to(posix_sys_py.parent) is False
        assert guard_executable_not_in_workspace(str(venv_ruff), ws, allow_node_bin=False) is None
        assert _guard_static_executable(ws, ["ruff", "check", "."], [str(venv_ruff), "check", "."]) is None
        assert guard_executable_not_in_workspace(str(untrusted_ruff), ws, allow_node_bin=False) is not None

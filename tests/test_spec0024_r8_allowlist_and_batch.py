# Role: adapter
"""Regressões R8 da Spec 0024: BatBadBut, allowlist estrita de pytest, executável nu/subárvore, -B em -E/-I e smoke-probe."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import static_analysis_adapter, verify_command_adapter
from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe
from suite.adapters.static_analysis_adapter import _guard_static_executable, run_repo_static_checks
from suite.adapters.verify_command_adapter import excluded_dir_set, is_in_excluded_dirs
from suite.policies.agent_gate_policy import is_safe_readonly_command, is_smoke_probe_command
from suite.policies.smoke_execution_policy import validate_pytest_readonly_args, validate_smoke_cmd_tokens
from suite.policies.verify_command_policy import validate_static_cmd_tokens


def _make_recorder() -> tuple[list[dict[str, Any]], Any]:
    calls: list[dict[str, Any]] = []

    def _rec(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env or {})})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    return calls, _rec


def test_r8_batbadbut_batch_backed_and_quoted_metachars() -> None:
    # Arrange / Act / Assert: wrappers .cmd/.bat e nomes batch-backed bloqueados com metacaracteres em aspas.
    blocked = (
        r'.\bin\suite-cli.cmd status "a&echo>pwn.txt"',
        r'.\bin\suite-cli.cmd status "a>pwn.txt"',
        r'.\bin\suite-cli.cmd status "a "" & echo>pwn.txt"',
        r'.\bin\suite-cli.cmd status "%COMSPEC%"',
        r".\bin\suite-cli status 'a&echo>pwn.txt'",
        "npm test 'a&echo>pwn.txt'",
        "npx vitest 'a&echo>pwn.txt'",
        r'.\bin\suite-cli.cmd status "a!PATH!"',
        r".\bin\suite-cli.cmd status 'a''b'",
        r'.\bin\suite-cli.bat status "a^b"',
        'npm test "a&echo>pwn.txt"',
        'npx vitest "%TEMP%"',
    )
    for bad in blocked:
        assert is_safe_readonly_command(bad) is False, bad

    # Controles positivos preservados (SQL com '>' cercado por espaços em aspas duplas e comandos limpos).
    allowed = (
        'bin/suite-cli project query --workspace . --sql "SELECT * FROM specs WHERE id > 1"',
        r'.\bin\suite-cli.cmd project query --workspace . --sql "SELECT * FROM specs WHERE id > 1"',
        "npm test",
        "npx vitest run",
        "git status",
    )
    for good in allowed:
        assert is_safe_readonly_command(good) is True, good


def test_r8_pytest_strict_readonly_allowlist_cross_layer() -> None:
    # Arrange: abreviações argparse, escrita em arquivo e plugins perigosos de pytest.
    blocked_arg_lists: tuple[list[str], ...] = (
        ["--debug=README.md"], ["--deb=README.md"], ["--config-file=evil.ini"], ["--confi=evil.ini"],
        ["--paste=all"], ["--baset=src"], ["--basetemp=src"], ["--override=log_file=pwn.log"],
        ["--junitx=out.xml"], ["--junit-x=out.xml"], ["--cache-c"], ["--log-file=src/pwn.py"],
        ["-o", "log_file=src/pwn.py"], ["-p", "evil_plugin"], ["-p=evil_plugin"], ["-p"],
        ["-k", "-x"], ["-k"], ["tests/test_x.py:ads"],
    )

    # Act / Assert: bloqueio consistente nas 3 fronteiras (policy direta, smoke_cmd e sandbox read-only).
    for args in blocked_arg_lists:
        ok_direct, reason_direct = validate_pytest_readonly_args(args)
        assert ok_direct is False and len(reason_direct) > 0, args
        for prefix in (["pytest"], ["python", "-m", "pytest"]):
            full_toks = [*prefix, *args]
            ok_sm, reason_sm = validate_smoke_cmd_tokens(full_toks)
            assert ok_sm is False and len(reason_sm) > 0, full_toks
            joined = " ".join(full_toks)
            assert is_safe_readonly_command(joined) is False, joined
            assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined

    # Controles positivos aceitos nas 3 fronteiras.
    accepted_cases: tuple[tuple[list[str], list[str]], ...] = (
        (["pytest"], ["-q", "-v", "-x", "--tb=short", "-ra", "-k", "smoke", "tests/test_x.py"]),
        (["pytest"], ["-p", "no:cacheprovider", "-q"]),
        (["python", "-m", "pytest"], ["-q", "--disable-warnings", "tests/test_x.py"]),
        (["pytest"], ["-qv", "-p=no:cacheprovider", "--tb", "short", "tests/test_x.py::test_ok"]),
    )
    for prefix, args in accepted_cases:
        assert validate_pytest_readonly_args(args) == (True, ""), args
        full_toks = [*prefix, *args]
        assert validate_smoke_cmd_tokens(full_toks) == (True, ""), full_toks
        joined = " ".join(full_toks)
        assert is_safe_readonly_command(joined) is True, joined
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is True, joined


def test_r8_static_bare_executable_and_path_subtree_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange / Act / Assert 1: validate_static_cmd_tokens exige executável nu sem caminho.
    for bad_static in (
        ["./mypy.exe", "."],
        [r".\tsc.cmd", "--noEmit"],
        ["../evil/ruff.exe", "."],
        ["C:/attacker/ruff.exe", "."],
        ["..ruff", "."],
    ):
        ok, reason = validate_static_cmd_tokens(bad_static)
        assert ok is False and len(reason) > 0, bad_static
    assert validate_static_cmd_tokens(["ruff", "check", "--no-cache", "."]) == (True, "")
    assert validate_static_cmd_tokens(["mypy", "."]) == (True, "")

    # Arrange 2: estrutura ws_root + CWD separado + node_modules/.bin/tsc auto-detectado.
    ws, other_cwd, outside = tmp_path / "ws_r8", tmp_path / "other_cwd", tmp_path / "outside"
    ws_sub, cwd_sub, node_bin = ws / "sub", other_cwd / "sub", ws / "node_modules" / ".bin"
    for folder in (ws_sub, cwd_sub, node_bin, outside):
        folder.mkdir(parents=True)
    tsc_name = "tsc.cmd" if os.name == "nt" else "tsc"
    mypy_name = "mypy.exe" if os.name == "nt" else "mypy"
    local_tsc, ws_sub_mypy, cwd_sub_mypy = node_bin / tsc_name, ws_sub / mypy_name, cwd_sub / mypy_name
    keep_file, outside_bin = ws / "keep.txt", outside / mypy_name
    for fpath, body in (
        (local_tsc, "tsc-local"),
        (ws_sub_mypy, "ws-sub-mypy"),
        (cwd_sub_mypy, "cwd-sub-mypy"),
        (outside_bin, "outside-mypy"),
        (keep_file, "intact"),
        (ws / "tsconfig.json", "{}\n"),
        (ws / "mypy.ini", "[mypy]\n"),
    ):
        fpath.write_text(body, encoding="utf-8")

    # Act / Assert 2: is_in_excluded_dirs respeita include_subtrees e falha fechado quando Path.resolve() lança OSError.
    monkeypatch.chdir(other_cwd)
    excl = excluded_dir_set((ws,))
    assert is_in_excluded_dirs(outside_bin, excl, include_subtrees=True) is False
    assert is_in_excluded_dirs(ws_sub_mypy, excl, include_subtrees=False) is False
    assert is_in_excluded_dirs(ws_sub_mypy, excl, include_subtrees=True) is True
    assert is_in_excluded_dirs(cwd_sub_mypy, excl, include_subtrees=True) is True
    orig_resolve = Path.resolve
    with monkeypatch.context() as mp:
        def _fail_target_resolve(self: Path, strict: bool = False) -> Path:
            if self == outside_bin:
                raise OSError(f"unresolvable: {self}")
            return orig_resolve(self, strict=strict)

        mp.setattr(Path, "resolve", _fail_target_resolve)
        assert is_in_excluded_dirs(outside_bin, excl, include_subtrees=True) is True

    # Act / Assert 3: _guard_static_executable bloqueia relativo e subárvore ws_root/CWD, preservando node_modules/.bin/tsc.
    assert _guard_static_executable(ws, ["mypy", "."], []) is not None
    assert _guard_static_executable(ws, ["mypy", "."], ["./sub/mypy.exe", "."]) is not None
    assert _guard_static_executable(ws, ["mypy", "."], [r".\sub\mypy.exe", "."]) is not None
    assert _guard_static_executable(ws, ["mypy", "."], [str(ws_sub_mypy.resolve()), "."]) is not None
    assert _guard_static_executable(ws, ["mypy", "."], [str(cwd_sub_mypy.resolve()), "."]) is not None
    assert _guard_static_executable(ws, ["mypy", "."], [str(local_tsc.resolve()), "."]) is not None
    assert _guard_static_executable(ws, ["tsc", "--noEmit"], [str(local_tsc.resolve()), "--noEmit"]) is None

    # Act / Assert 4: run_repo_static_checks(runner=None) rejeita subárvore/relativo sem invocar run_silent e libera tsc local.
    monkeypatch.setattr(verify_command_adapter, "find_python_sibling_tool", lambda _n: None)
    monkeypatch.setattr(static_analysis_adapter, "find_python_sibling_tool", lambda _n: None)
    invoked: list[list[str]] = []

    def _fake_run_silent(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        invoked.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(static_analysis_adapter, "run_silent", _fake_run_silent)
    for poisoned_dir in (ws_sub, cwd_sub):
        monkeypatch.setenv("PATH", str(poisoned_dir))
        res_sub = run_repo_static_checks(ws, "python", available_tools={"mypy"})
        assert res_sub["ok"] is False and "workspace/cwd" in res_sub["error"].lower(), (poisoned_dir, res_sub)
    assert invoked == []

    with monkeypatch.context() as mp:
        mp.setattr(static_analysis_adapter, "_resolve_static_argv", lambda _r, _c: ["./sub/mypy.exe", "."])
        res_rel = run_repo_static_checks(ws, "python", available_tools={"mypy"})
        assert res_rel["ok"] is False and "relativo" in res_rel["error"].lower(), res_rel
    assert invoked == []

    monkeypatch.setenv("PATH", "")
    res_tsc = run_repo_static_checks(ws, "node")
    assert res_tsc["ok"] is True and len(invoked) == 1, (res_tsc, invoked)
    assert Path(invoked[0][0]).resolve() == local_tsc.resolve()
    assert invoked[0][1:] == ["--noEmit"]
    assert keep_file.read_text(encoding="utf-8") == "intact"
    assert local_tsc.read_text(encoding="utf-8") == "tsc-local"


def test_r8_smoke_probe_injects_dash_b_for_python_e_and_i(tmp_path: Path) -> None:
    # Arrange
    ws = tmp_path / "ws_py_b"
    (ws / "tests").mkdir(parents=True)
    app_py, test_ok, keep_py = ws / "app.py", ws / "tests" / "test_ok.py", ws / "keep.py"
    app_py.write_text("print('ok')\n", encoding="utf-8")
    test_ok.write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    keep_py.write_text("KEEP = 1\n", encoding="utf-8")
    calls, rec = _make_recorder()

    # Act / Assert: python -I e python -E recebem -B logo após executável; -B já presente não duplica.
    for cmd_override, flag in (("python -I app.py", "-I"), ("python -E app.py", "-E"), ("python3 -E app.py", "-E"), ("py -E app.py", "-E")):
        res = execute_isolated_smoke_probe(ws, cmd_override=cmd_override, runner=rec)
        assert res["ok"] is True and res["executed"] is True, (cmd_override, res)
        argv = calls[-1]["argv"]
        assert argv[1] == "-B" and argv[2] == flag and Path(argv[3]) == app_py.resolve(), argv

    for cmd_existing, flag in (("python -B -I app.py", "-I"), ("python -B -E app.py", "-E")):
        res = execute_isolated_smoke_probe(ws, cmd_override=cmd_existing, runner=rec)
        assert res["ok"] is True and res["executed"] is True, (cmd_existing, res)
        argv = calls[-1]["argv"]
        assert argv.count("-B") == 1 and argv[1:3] == ["-B", flag] and Path(argv[3]) == app_py.resolve(), argv

    res_o = execute_isolated_smoke_probe(ws, cmd_override="python -O app.py", runner=rec)
    assert res_o["ok"] is True and "-B" not in calls[-1]["argv"] and calls[-1]["argv"][1] == "-O"
    for bad_e in (["python", "-e", "app.py"], ["python", "-Ec", "1"], ["node", "-E", "app.js"]):
        assert validate_smoke_cmd_tokens(bad_e)[0] is False, bad_e
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "python -E app.py"') is True
    assert is_safe_readonly_command("python -E src/suite/controllers/suite_cli.py status") is True
    assert is_safe_readonly_command("powershell -E cAB3AG4A") is False
    assert is_safe_readonly_command("python -E src/suite/controllers/suite_cli.py status -E") is False

    res_mod = execute_isolated_smoke_probe(ws, cmd_override="python -I -m pytest -q tests/test_ok.py", runner=rec)
    assert res_mod["ok"] is True and calls[-1]["argv"][1:3] == ["-B", "-I"]
    assert keep_py.read_text(encoding="utf-8") == "KEEP = 1\n"
    assert not (ws / "__pycache__").exists()


def test_r8_is_smoke_probe_command_non_safe_py_init_flags() -> None:
    # Arrange / Act / Assert: detecta smoke-probe segmentado mesmo com flags Python fora de SAFE_PY_INIT_FLAGS.
    detected = (
        'py -3 src/suite/controllers/suite_cli.py smoke"-"probe --cmd "python -m pytest"',
        "python -W ignore src/suite/controllers/suite_cli.py smoke'-'probe --workspace .",
        'python -X utf8 src/suite/controllers/suite_cli.py smoke"-"probe --workspace .',
    )
    for cmd in detected:
        assert is_smoke_probe_command(cmd) is True, cmd
        assert is_safe_readonly_command(cmd) is False, cmd

    for non_probe in (
        "bin/suite-cli status",
        "py -3 src/suite/controllers/suite_cli.py status",
        "python -W ignore app.py",
        "",
    ):
        assert is_smoke_probe_command(non_probe) is False, non_probe

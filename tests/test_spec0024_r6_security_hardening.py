# Role: adapter
"""Regressões R6 da Spec 0024: timeout estrito/@(, parser differential \\"/\\', env expansion, allowlist Node e CWD shadowing."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import verify_command_adapter
from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe
from suite.adapters.verify_command_adapter import _normalize_executable, which_without_cwd
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import (
    _validate_node_smoke_args,
    _validate_runner_allowlist,
    validate_smoke_cmd_tokens,
)
from suite.policies.verify_command_policy import validate_static_cmd_tokens, validate_verify_cmd_tokens


def _make_recorder() -> tuple[list[dict[str, Any]], Any]:
    calls: list[dict[str, Any]] = []

    def _rec(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env or {})})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    return calls, _rec


def test_r6_timeout_strict_validation_and_ps_subexpression() -> None:
    # Arrange / Act / Assert: controles positivos (inteiros e decimais estritamente positivos).
    for good_cmd in (
        "bin/suite-cli smoke-probe --timeout 15 --json",
        "bin/suite-cli smoke-probe --timeout=2.5 --json",
        "bin/suite-cli smoke-probe --timeout 0.5 --json",
        "bin/suite-cli smoke-probe --timeout=0.05 --json",
    ):
        assert is_safe_readonly_command(good_cmd) is True, good_cmd

    # Rejeição estrita de expressões PowerShell (), @(), expansão de env, zero, negativos e não-numéricos.
    bad_cmds = (
        r".\bin\suite-cli.cmd smoke-probe --timeout ([IO.File]::WriteAllText('pwn.txt','x'))",
        r".\bin\suite-cli.cmd smoke-probe --timeout @([IO.File]::Delete('README.md'))",
        r"git status @([IO.File]::Delete('README.md'))",
        "bin/suite-cli smoke-probe --timeout $TEMP",
        "bin/suite-cli smoke-probe --timeout=%TEMP%",
        "bin/suite-cli smoke-probe --timeout 0",
        "bin/suite-cli smoke-probe --timeout=0.0",
        "bin/suite-cli smoke-probe --timeout -5",
        "bin/suite-cli smoke-probe --timeout abc",
        "bin/suite-cli smoke-probe --timeout",
        "bin/suite-cli smoke-probe --timeout --json",
        "bin/suite-cli smoke-probe --timeout=",
    )
    for bad_cmd in bad_cmds:
        assert is_safe_readonly_command(bad_cmd) is False, bad_cmd


def test_r6_parser_differential_escaped_quotes_blocked() -> None:
    # Arrange / Act / Assert: aspas escapadas \" e \' bloqueadas fail-closed (incl. payloads de encadeamento).
    bad_cmds = (
        r'bin/suite-cli status "a\"" ; rm -rf / # "',
        r"bin/suite-cli status 'a'\' ; rm -rf / #'",
        r'git status "a\"b"',
        r"git status 'a\'b'",
    )
    for bad_cmd in bad_cmds:
        assert is_safe_readonly_command(bad_cmd) is False, repr(bad_cmd)

    # Controles positivos sem aspas escapadas.
    assert is_safe_readonly_command("bin/suite-cli status") is True
    assert is_safe_readonly_command('git status "clean"') is True


def test_r6_smoke_cmd_env_expansion_blocked(tmp_path: Path) -> None:
    # Arrange
    ws = tmp_path / "ws_env"
    ws.mkdir()
    (ws / "app.py").write_text("# Role: controller\nprint('ok')\n", encoding="utf-8")
    calls, rec = _make_recorder()

    blocked_cmds = (
        ["python", "${HOME}/evil.py"],
        ["python", "$TEMP/evil.py"],
        ["python", "app.py", "$GITHUB_TOKEN"],
        ["python", "%TEMP%/evil.py"],
    )

    # Act / Assert: bloqueado em smoke_execution_policy, agent_gate_policy e smoke_probe_adapter.
    for cmd in blocked_cmds:
        joined = " ".join(cmd)
        ok, reason = validate_smoke_cmd_tokens(cmd)
        assert ok is False and len(reason) > 0, cmd
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined
        res = execute_isolated_smoke_probe(ws, cmd_override=joined, runner=rec)
        assert res["ok"] is False and res["executed"] is False, joined
    assert calls == []

    # Controle positivo preservado.
    assert validate_smoke_cmd_tokens(["python", "app.py", "--help"]) == (True, "")
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "python app.py --help"') is True


def test_r6_node_allowlist_js_blocks_and_unsupported_runner_fallback(tmp_path: Path) -> None:
    # Arrange
    ws = tmp_path / "ws_node_r6"
    ws.mkdir()
    (ws / "app.js").write_text("console.log('ok');\n", encoding="utf-8")
    (ws / "cli.js").write_text("console.log('cli');\n", encoding="utf-8")
    calls, rec = _make_recorder()

    blocked_js_cmds = (
        ["node", "--inspect", "app.js"],
        ["node", "--inspect-brk", "app.js"],
        ["node", "--inspect-wait", "app.js"],
        ["node", "--inspect_brk", "app.js"],
        ["node", "--test-global-setup=./pwn.js", "app.js"],
        ["node", "--test_global_setup=./pwn.js", "app.js"],
        ["node", "--env-file=./x.env", "app.js"],
        ["node", "--env-file-if-exists=./x.env", "app.js"],
    )

    # Act / Assert: bloqueados em smoke, verify, static, agent_gate e smoke_probe_adapter.
    for cmd in blocked_js_cmds:
        joined = " ".join(cmd)
        for validator in (validate_smoke_cmd_tokens, validate_verify_cmd_tokens, validate_static_cmd_tokens):
            ok, reason = validator(cmd)
            assert ok is False and len(reason) > 0, (validator.__name__, cmd)
        assert is_safe_readonly_command(joined) is False, joined
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined
        res = execute_isolated_smoke_probe(ws, cmd_override=joined, runner=rec)
        assert res["ok"] is False and res["executed"] is False, joined
    assert calls == []

    # Rejeição estrita de no-ops sem script (--version/-v/--help/-h), flags Node fora da allowlist e alvos inseguros.
    for bad_node in (
        ["node", "--version"],
        ["node", "-v"],
        ["node", "--help"],
        ["node", "-h"],
        ["node", "--expose-gc", "app.js"],
        ["node", "../evil.js"],
        ["node", "/abs.js"],
        ["node", "\\abs.js"],
        ["node", "--no-warnings"],
    ):
        joined_bad = " ".join(bad_node)
        ok, reason = validate_smoke_cmd_tokens(bad_node)
        assert ok is False and len(reason) > 0, bad_node
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined_bad}"') is False, joined_bad
    assert _validate_node_smoke_args(["app.js", "--inspect"])[0] is False
    assert _validate_node_smoke_args([])[0] is False
    assert _validate_node_smoke_args(["--no-warnings"])[0] is False
    assert validate_verify_cmd_tokens(["node", "--version"])[0] is False
    assert validate_static_cmd_tokens(["node", "--version"])[0] is False

    # Controles positivos em validate_smoke_cmd_tokens e smoke-probe (exigem script real do projeto).
    for good_node in (
        ["node", "--no-warnings", "cli.js", "--help"],
        ["node", "--check", "app.js"],
        ["node", "--enable-source-maps", "app.js"],
    ):
        joined_good = " ".join(good_node)
        assert validate_smoke_cmd_tokens(good_node) == (True, ""), good_node
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined_good}"') is True, joined_good

    # Fallback fail-closed para runner não suportado.
    ok_fb, reason_fb = _validate_runner_allowlist(["ruby", "app.rb"], "ruby")
    assert ok_fb is False and "nao suportado" in reason_fb
    ok_un, reason_un = validate_smoke_cmd_tokens(["ruby", "app.rb"])
    assert ok_un is False and len(reason_un) > 0
    ok_mypy, reason_mypy = validate_smoke_cmd_tokens(["mypy", "src"])
    assert ok_mypy is False and len(reason_mypy) > 0


def test_r6_verify_command_adapter_neutralizes_cwd_shadowing_in_shutil_which(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange: decoys mypy.exe e mypy no CWD + diretório confiável irmão fora do CWD.
    cwd_dir = tmp_path / "cwd"
    cwd_dir.mkdir()
    decoy_exe = cwd_dir / "mypy.exe"
    decoy_bare = cwd_dir / "mypy"
    decoy_exe.write_text("decoy-exe", encoding="utf-8")
    decoy_bare.write_text("decoy-bare", encoding="utf-8")
    trusted_bin = tmp_path / "trusted_bin"
    trusted_bin.mkdir()
    trusted_mypy = trusted_bin / ("mypy.exe" if os.name == "nt" else "mypy")
    trusted_mypy.write_text("trusted-bin", encoding="utf-8")
    if os.name != "nt":
        trusted_mypy.chmod(0o755)
        decoy_bare.chmod(0o755)

    monkeypatch.chdir(cwd_dir)

    # Act 1: ambiente real com decoys no CWD.
    norm_default = _normalize_executable(["mypy", "src"])

    # Assert 1: nunca resolve para decoy no CWD ou sua subárvore (non-clobber preservado).
    assert norm_default[1:] == ["src"]
    assert norm_default[0] not in {str(decoy_exe), str(decoy_bare)}
    if Path(norm_default[0]).is_absolute():
        assert Path(norm_default[0]).resolve().parent != cwd_dir.resolve()
        assert not Path(norm_default[0]).resolve().is_relative_to(cwd_dir.resolve())
    else:
        assert norm_default[0] == "mypy"
    assert decoy_exe.read_text(encoding="utf-8") == "decoy-exe"
    assert decoy_bare.read_text(encoding="utf-8") == "decoy-bare"

    # Act 2: PATH explicitamente envenenado com '.' e CWD, sem e com diretório confiável irmão.
    monkeypatch.setattr(verify_command_adapter, "find_python_sibling_tool", lambda _name: None)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(cwd_dir)]))
    assert which_without_cwd("mypy") is None
    assert _normalize_executable(["mypy", "src"]) == ["mypy", "src"]

    monkeypatch.setenv("PATH", os.pathsep.join([".", str(cwd_dir), str(trusted_bin)]))
    resolved_trusted = which_without_cwd("mypy")
    norm_trusted = _normalize_executable(["mypy", "src"])

    # Assert 2: pula CWD/'.' e resolve exatamente para o diretório confiável.
    assert resolved_trusted is not None and Path(resolved_trusted).resolve() == trusted_mypy.resolve()
    assert norm_trusted[1:] == ["src"] and Path(norm_trusted[0]).resolve() == trusted_mypy.resolve()
    assert trusted_mypy.read_text(encoding="utf-8") == "trusted-bin"

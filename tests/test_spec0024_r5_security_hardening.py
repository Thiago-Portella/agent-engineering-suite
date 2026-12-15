# Role: adapter
"""Regressões R5 da Spec 0024: hardening contra newline chaining, marker hijacking, env/glob workspace, preload underscore, decoy suite_cli, case drift e CWD shadowing."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe
from suite.adapters.verify_command_adapter import _normalize_executable
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import _is_safe_cargo_val, validate_smoke_cmd_tokens
from suite.policies.static_analysis_policy import plan_static_checks
from suite.policies.verify_command_policy import validate_static_cmd_tokens, validate_verify_cmd_tokens


def _make_recorder() -> tuple[list[dict[str, Any]], Any]:
    calls: list[dict[str, Any]] = []

    def _rec(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env or {})})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    return calls, _rec


def test_r5_agent_gate_newline_chaining_and_marker_hijacking() -> None:
    # Arrange / Act / Assert: fail-closed para LF, CR e NUL (mata mutantes de controle de linha).
    for bad_ctrl in (
        "bin/suite-cli status\nbin/suite-cli verify",
        "git status\rpython evil.py",
        "\x00",
        "git status\x00evil",
        "\n",
        "\r",
    ):
        assert is_safe_readonly_command(bad_ctrl) is False, repr(bad_ctrl)
    assert is_safe_readonly_command("") is True

    # Marker hijacking por substring dentro de argumentos/flags ou executáveis arbitrários.
    hijack_cmds = (
        'bin/suite-cli smoke-probe --workspace ../../other --cmd "python evil.py suite-cli.cmd status"',
        'bin/suite-cli project upsert-note --workspace . --id pwn --kind pitfall --topic x --body "suite-cli.cmd status"',
        'python src/suite/controllers/suite_cli.py checkpoint save --label "suite-cli.cmd status"',
        'powershell -File evil.ps1 "suite-cli.cmd status"',
        "PYTHONPATH=../evil python -m suite.controllers.suite_cli status",
        "PYTHONPATH=src",
        "python -B",
        "python -m",
        "python tools/dev.py unknown",
        "bin/suite-cli smoke-probe --json=1",
    )
    for cmd in hijack_cmds:
        assert is_safe_readonly_command(cmd) is False, cmd

    # Comandos legítimos preservados.
    safe_cmds = (
        "bin/suite-cli status",
        r".\bin\suite-cli.cmd smoke-probe --workspace . --json",
        "PYTHONPATH=src python -B -m suite.controllers.suite_cli status",
        'bin/suite-cli smoke-probe --workspace sub/dir --cmd "python app.py" --json',
        "python tools/dev.py check",
        "python tools/dev.py doctor",
        "python -m pytest -q",
    )
    for cmd in safe_cmds:
        assert is_safe_readonly_command(cmd) is True, cmd


def test_r5_smoke_probe_workspace_env_globs_and_traversal_blocked() -> None:
    bad_workspaces = (
        "$HOME",
        "$TEMP",
        "${HOME}",
        "%TEMP%",
        "%USERPROFILE%",
        "*",
        "?",
        "sub/../..",
    )
    for ws_val in bad_workspaces:
        assert is_safe_readonly_command(f"bin/suite-cli smoke-probe --workspace {ws_val} --json") is False, ws_val
        assert is_safe_readonly_command(f"bin/suite-cli smoke-probe --workspace={ws_val} --json") is False, ws_val
    assert is_safe_readonly_command("bin/suite-cli smoke-probe --workspace") is False
    assert is_safe_readonly_command("bin/suite-cli smoke-probe --workspace --json") is False

    for good_ws in (".", "sub/dir"):
        assert is_safe_readonly_command(f"bin/suite-cli smoke-probe --workspace {good_ws} --json") is True, good_ws
        assert is_safe_readonly_command(f"bin/suite-cli smoke-probe --workspace={good_ws} --timeout=5 --json") is True, good_ws


def test_r5_node_bun_underscore_preload_rce_blocked(tmp_path: Path) -> None:
    ws = tmp_path / "ws_node"
    ws.mkdir()
    (ws / "app.js").write_text("console.log('ok');\n", encoding="utf-8")
    calls, rec = _make_recorder()

    blocked_cmds = (
        ["node", "--experimental_loader", "./pwn.mjs", "app.js"],
        ["node", "--experimental_loader=./pwn.mjs", "app.js"],
        ["node", "--test_reporter", "./pwn.js"],
        ["node", "--test_reporter=./pwn.js", "app.js"],
        ["bun", "--experimental_loader", "./pwn.mjs", "app.js"],
    )
    for cmd in blocked_cmds:
        joined = " ".join(cmd)
        for validator in (validate_verify_cmd_tokens, validate_static_cmd_tokens, validate_smoke_cmd_tokens):
            ok, reason = validator(cmd)
            assert ok is False and len(reason) > 0, (validator.__name__, cmd)
        assert is_safe_readonly_command(joined) is False, joined
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined
        res = execute_isolated_smoke_probe(ws, cmd_override=joined, runner=rec)
        assert res["ok"] is False and res["executed"] is False, joined
    assert calls == []

    # Controle positivo: flags normais do Node/Bun seguem aceitas onde permitido.
    node_ok = ["node", "--no-warnings", "app.js"]
    assert validate_verify_cmd_tokens(node_ok) == (True, "")
    assert validate_static_cmd_tokens(node_ok) == (True, "")
    assert validate_smoke_cmd_tokens(node_ok) == (True, "")
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "node --no-warnings app.js"') is True
    assert validate_verify_cmd_tokens(["bun", "app.js"]) == (True, "")
    assert validate_static_cmd_tokens(["bun", "app.js"]) == (True, "")
    assert validate_smoke_cmd_tokens(["bun", "app.js"])[0] is False


def test_r5_decoy_suite_cli_case_sensitivity_and_cargo_val_boundaries(tmp_path: Path) -> None:
    ws = tmp_path / "ws_smoke"
    ws.mkdir()
    (ws / "app.py").write_text("# Role: controller\nprint('ok')\n", encoding="utf-8")
    (ws / "main.nvgt").write_text("void main() {}\n", encoding="utf-8")
    calls, rec = _make_recorder()

    # Decoy suite_cli.py e flags Python fora de SAFE_PY_INIT_FLAGS.
    decoy_cmds = (
        ["python", "-X", "suite_cli.py", "status", "src/suite/controllers/suite_cli.py", "verify"],
        ["python", "-W", "ignore", "app.py"],
        ["python", "app.py", "src/suite/controllers/suite_cli.py"],
        ["python", "-B"],
    )
    for cmd in decoy_cmds:
        joined = " ".join(cmd)
        ok, reason = validate_smoke_cmd_tokens(cmd)
        assert ok is False and len(reason) > 0, cmd
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined
        assert execute_isolated_smoke_probe(ws, cmd_override=joined, runner=rec)["ok"] is False, joined
    assert calls == []
    assert validate_smoke_cmd_tokens(["python", "-B", "src/suite/controllers/suite_cli.py", "status"]) == (True, "")
    assert validate_smoke_cmd_tokens(["python", "-B", "app.py", "--help"]) == (True, "")

    # Case-sensitivity alinhado entre policy e adapters (cargo check, go build, nvgt -c).
    for bad_case in (["cargo", "CHECK", "--locked"], ["go", "BUILD", "./..."], ["nvgt", "-C", "main.nvgt"]):
        joined = " ".join(bad_case)
        ok, reason = validate_smoke_cmd_tokens(bad_case)
        assert ok is False and len(reason) > 0, bad_case
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined
        assert execute_isolated_smoke_probe(ws, cmd_override=joined, runner=rec)["ok"] is False, joined
    assert validate_verify_cmd_tokens(["nvgt", "-C", "main.nvgt"])[0] is False
    assert validate_static_cmd_tokens(["nvgt", "-C", "main.nvgt"])[0] is False
    with pytest.raises(ValueError, match="-C"):
        plan_static_checks("nvgt", available_tools={"nvgt"}, custom_argv=["nvgt", "-C", "main.nvgt"])
    assert validate_smoke_cmd_tokens(["go", "build", "-c", ".", "./..."])[0] is False
    assert calls == []

    for good_case in (
        ["cargo", "check", "--locked"],
        ["go", "build", "./..."],
        ["go", "build", "-C", ".", "./..."],
        ["nvgt", "-c", "main.nvgt"],
    ):
        assert validate_smoke_cmd_tokens(good_case) == (True, ""), good_case
    assert validate_static_cmd_tokens(["nvgt", "-c", "main.nvgt"]) == (True, "")

    # Fronteiras de _is_safe_cargo_val (mata mutante And->Or e '..' em smoke_execution_policy.py:94).
    assert validate_smoke_cmd_tokens(["cargo", "check", "--locked", "--package", "pkg_ok"]) == (True, "")
    assert validate_smoke_cmd_tokens(["cargo", "check", "--locked", "--package=pkg_ok"]) == (True, "")
    for bad_cargo in (
        ["cargo", "check", "--locked", "--package", "-bad"],
        ["cargo", "check", "--locked", "--package=-bad"],
        ["cargo", "check", "--locked", "--package", ""],
        ["cargo", "check", "--locked", "--package="],
        ["cargo", "check", "--locked", "--package"],
        ["cargo", "check", "--locked", "--package", "a..b"],
    ):
        ok, reason = validate_smoke_cmd_tokens(bad_cargo)
        assert ok is False and len(reason) > 0, bad_cargo

    assert _is_safe_cargo_val("--package", "pkg_ok") is True
    assert _is_safe_cargo_val("--package", "-bad") is False
    assert _is_safe_cargo_val("--package", "") is False
    assert _is_safe_cargo_val("--package", "a..b") is False
    assert _is_safe_cargo_val("--manifest-path", "Cargo.toml") is True
    assert _is_safe_cargo_val("--manifest-path", "../Cargo.toml") is False


def test_r5_verify_command_adapter_prevents_cwd_executable_shadowing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange: arquivos locais falsos no CWD tentando sequestrar executável relativo.
    local_py = tmp_path / "python"
    local_py_exe = tmp_path / "python.exe"
    local_ruff = tmp_path / "ruff"
    local_py.write_text("", encoding="utf-8")
    local_py_exe.write_text("", encoding="utf-8")
    local_ruff.write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    real_py = resolve_real_python_executable()

    # Act
    norm_py = _normalize_executable(["python", "-V"])
    norm_py_exe = _normalize_executable(["python.exe", "-V"])
    norm_ruff = _normalize_executable(["ruff", "check", "."])
    norm_abs = _normalize_executable([real_py, "-V"])

    # Assert: resolve para executável real absoluto, nunca para arquivo relativo do CWD (non-clobber).
    assert norm_py == [real_py, "-V"]
    assert Path(norm_py[0]).is_absolute() and Path(norm_py[0]).resolve() != local_py.resolve()
    assert norm_py[0] not in {"python", "./python"}
    assert norm_py_exe == [real_py, "-V"]
    assert Path(norm_py_exe[0]).resolve() != local_py_exe.resolve()
    assert norm_ruff[1:] == ["check", "."]
    assert Path(norm_ruff[0]).is_absolute() and Path(norm_ruff[0]).resolve() != local_ruff.resolve()
    assert norm_abs == [real_py, "-V"]
    assert local_py.read_text(encoding="utf-8") == ""

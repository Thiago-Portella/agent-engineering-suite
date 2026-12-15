# Role: adapter
"""Regressões R20 da Spec 0024: sanitização de suite_env['PATH']/argv auto-detectado e '..' com espaços no head."""

from __future__ import annotations
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import pytest
from suite.adapters import verification_state_adapter
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.policies.agent_gate_policy import _parse_suite_or_python_head, is_safe_readonly_command


def _write_exe_pair(base_dir: Path, name: str, marker: str) -> tuple[Path, Path]:
    base_dir.mkdir(parents=True, exist_ok=True)
    exe_p, bare_p = base_dir / f"{name}.exe", base_dir / name
    exe_p.write_text(f"{marker}-exe", encoding="utf-8"); bare_p.write_text(f"{marker}-bare", encoding="utf-8")
    if os.name != "nt": bare_p.chmod(0o755)
    return exe_p, bare_p


def _assert_sanitized_path(env: dict[str, str] | None, *, ws_root: Path, ws_sub: Path, sys_bin: Path, py_dir: Path) -> None:
    assert env is not None and "PATH" in env
    parts = [p for p in env["PATH"].split(os.pathsep) if p]
    resolved = {Path(p).resolve() for p in parts}
    assert "./sub" not in parts and "sub" not in parts
    assert ws_sub.resolve() not in resolved and ws_root.resolve() not in resolved
    assert sys_bin.resolve() in resolved and py_dir in resolved


def test_r20_1_auto_detected_runner_normalized_and_suite_env_path_sanitized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_root, cwd_dir, sys_bin = tmp_path / "ws", tmp_path / "cwd", tmp_path / "sys_bin"
    ws_sub = ws_root / "sub"; cwd_dir.mkdir()
    decoy_sub_exe, _ = _write_exe_pair(ws_sub, "go", "decoy-sub")
    decoy_root_exe, _ = _write_exe_pair(ws_root, "go", "decoy-root")
    sys_exe, sys_bare = _write_exe_pair(sys_bin, "go", "sys")
    go_mod = ws_root / "go.mod"; go_mod.write_text("module example.com/r20\ngo 1.22\n", encoding="utf-8")
    expected_sys = (sys_exe if os.name == "nt" else sys_bare).resolve()
    py_dir = Path(resolve_real_python_executable()).parent.resolve()
    captured: list[tuple[list[str], dict[str, str] | None]] = []

    def _fake_run(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: float | None = None) -> Any:
        captured.append((list(argv), dict(env) if env is not None else None))
        return SimpleNamespace(returncode=0, stdout="1 passed\n", stderr="")
    monkeypatch.setattr(verification_state_adapter, "run_silent", _fake_run)
    monkeypatch.chdir(cwd_dir); monkeypatch.setenv("PATH", os.pathsep.join(["./sub", str(ws_sub), str(sys_bin)]))
    res = verification_state_adapter.execute_full_workspace_verification(str(ws_root), [], [])
    assert res["ok"] is True and res["static_passed"] is True and res["smoke_passed"] is True
    suite_calls = [(argv, env) for argv, env in captured if argv[1:] == ["test", "./..."]]
    assert len(suite_calls) == 1
    suite_argv, suite_env = suite_calls[0]
    assert suite_argv[0] != "go" and Path(suite_argv[0]).is_absolute()
    assert Path(suite_argv[0]).resolve() == expected_sys
    assert Path(suite_argv[0]).resolve() not in {decoy_sub_exe.resolve(), decoy_root_exe.resolve()}
    _assert_sanitized_path(suite_env, ws_root=ws_root, ws_sub=ws_sub, sys_bin=sys_bin, py_dir=py_dir)
    for _, call_env in captured:
        _assert_sanitized_path(call_env, ws_root=ws_root, ws_sub=ws_sub, sys_bin=sys_bin, py_dir=py_dir)
    assert decoy_sub_exe.read_text(encoding="utf-8") == "decoy-sub-exe"
    assert decoy_root_exe.read_text(encoding="utf-8") == "decoy-root-exe"
    assert go_mod.read_text(encoding="utf-8") == "module example.com/r20\ngo 1.22\n"


def test_r20_2_plain_tests_subproc_receives_sanitized_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_root, cwd_dir, sys_bin = tmp_path / "py_ws", tmp_path / "cwd", tmp_path / "sys_bin"
    ws_sub = ws_root / "sub"
    (ws_root / "tests").mkdir(parents=True); ws_sub.mkdir(); cwd_dir.mkdir(); sys_bin.mkdir()
    test_file = ws_root / "tests" / "test_ok.py"; test_file.write_text("def test_add():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    py_dir, orig_plain = Path(resolve_real_python_executable()).parent.resolve(), verification_state_adapter._run_plain_tests_subproc
    plain_envs: list[dict[str, str] | None] = []; run_calls: list[tuple[list[str], dict[str, str] | None]] = []

    def _spy_plain(py_exe: str, root: Path, paths: list[Path], timeout_sec: float = 30.0, *, env: dict[str, str] | None = None) -> Any:
        plain_envs.append(dict(env) if env is not None else None); return orig_plain(py_exe, root, paths, timeout_sec, env=env)
    def _fake_run(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: float | None = None) -> Any:
        run_calls.append((list(argv), dict(env) if env is not None else None)); return SimpleNamespace(returncode=0, stdout="1 passed\n", stderr="")
    monkeypatch.setattr(verification_state_adapter, "_run_plain_tests_subproc", _spy_plain)
    monkeypatch.setattr(verification_state_adapter, "run_silent", _fake_run)
    monkeypatch.chdir(cwd_dir); monkeypatch.setenv("PATH", os.pathsep.join(["./sub", str(ws_sub), str(sys_bin)]))
    res = verification_state_adapter.execute_full_workspace_verification(str(ws_root), [], [])
    assert res["ok"] is True and len(plain_envs) == 1
    plain_calls = [(argv, env) for argv, env in run_calls if verification_state_adapter._PLAIN_RUNNER in argv]
    assert len(plain_calls) == 1
    _assert_sanitized_path(plain_envs[0], ws_root=ws_root, ws_sub=ws_sub, sys_bin=sys_bin, py_dir=py_dir)
    _assert_sanitized_path(plain_calls[0][1], ws_root=ws_root, ws_sub=ws_sub, sys_bin=sys_bin, py_dir=py_dir)
    assert test_file.read_text(encoding="utf-8") == "def test_add():\n    assert 1 + 1 == 2\n"


def test_r20_3_parse_suite_or_python_head_blocks_padded_dotdot_and_preserves_controls() -> None:
    for cmd in ('"C:/foo/.. /bin/suite-cli.cmd" status', '"C:/foo/ ../bin/suite-cli.cmd" status', '"C:/foo/.. /python.exe" -m pytest -q', 'python "C:/foo/.. /src/suite/controllers/suite_cli.py" status', 'python "C:/foo/ ../src/suite/controllers/suite_cli.py" status', 'python "C:\\foo\\.. \\src\\suite\\controllers\\suite_cli.py" status'):
        assert is_safe_readonly_command(cmd) is False, f"Deveria bloquear: {cmd}"
    assert _parse_suite_or_python_head(["C:/foo/.. /bin/suite-cli.cmd", "status"]) == ("", [], 0)
    assert _parse_suite_or_python_head(["C:/foo/.. /python.exe", "-m", "pytest", "-q"]) == ("", [], 0)
    assert _parse_suite_or_python_head(["python", "C:/foo/.. /src/suite/controllers/suite_cli.py", "status"]) == ("", [], 0)
    for cmd in ('"C:/my..dir/bin/suite-cli.cmd" status', '"C:/my..dir/python.exe" -m pytest -q', 'python "C:/my..dir/src/suite/controllers/suite_cli.py" status'):
        assert is_safe_readonly_command(cmd) is True, f"Deveria aceitar: {cmd}"
    assert _parse_suite_or_python_head(["C:/my..dir/bin/suite-cli.cmd", "status"]) == ("suite-cli", ["status"], 0)
    assert _parse_suite_or_python_head(["C:/my..dir/python.exe", "-m", "pytest", "-q"]) == ("pytest", ["-q"], 1)
    assert _parse_suite_or_python_head(["python", "C:/my..dir/src/suite/controllers/suite_cli.py", "status"]) == ("suite-cli", ["status"], 1)

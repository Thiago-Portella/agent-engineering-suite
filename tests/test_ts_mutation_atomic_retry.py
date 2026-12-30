"""Testes TDD de retry atômico e restauração fail-closed sob locks transitórios Windows em ts_mutation_adapter."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from suite.adapters import ts_mutation_adapter
from suite.adapters.ts_mutation_adapter import _atomic_write_bytes, _restore_original_bytes, run_isolated_ts_mutation_trial

SAMPLE_MUTABLE_TS = b"// Role: policy\nexport const isEqual = (a: number, b: number): boolean => a === b;\n"


class _WinErrorOS(OSError):
    """OSError com winerror explícito sem ser subclasse de PermissionError."""

    def __init__(self, winerror: int, message: str = "sharing violation") -> None:
        super().__init__(message)
        self._winerror = winerror

    @property
    def winerror(self) -> int:
        return self._winerror


def test_atomic_write_bytes_retries_permission_error_with_increasing_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "sample.ts"
    target.write_bytes(b"old\n")
    payload = b"export const value = 42;\n"
    real_replace, calls, sleeps = os.replace, 0, []

    def flaky_replace(src: Any, dst: Any) -> None:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise PermissionError("[WinError 5] Acesso negado")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    _atomic_write_bytes(target, payload)
    assert target.read_bytes() == payload
    assert calls == 3
    assert len(sleeps) == 2
    assert sleeps[0] > 0
    assert sleeps[1] > sleeps[0]
    assert list(tmp_path.glob(".suite_ts_mut_*.tmp")) == []


def test_atomic_write_bytes_retries_winerror_32_non_permission_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "sharing.ts"
    target.write_bytes(b"initial\n")
    payload = b"export const ok = true;\n"
    err32 = _WinErrorOS(32, "[WinError 32] The process cannot access the file")
    assert isinstance(err32, OSError)
    assert not isinstance(err32, PermissionError)
    assert err32.winerror == 32
    real_replace, calls, sleeps = os.replace, 0, []

    def flaky_replace(src: Any, dst: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise err32
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    _atomic_write_bytes(target, payload)
    assert target.read_bytes() == payload
    assert calls == 2
    assert len(sleeps) == 1
    assert sleeps[0] > 0
    assert list(tmp_path.glob(".suite_ts_mut_*.tmp")) == []


@pytest.mark.parametrize("exc", [FileNotFoundError("dir vanished"), OSError("disk full"), _WinErrorOS(112, "disk full")])
def test_atomic_write_bytes_fails_fast_on_non_lock_oserror_and_cleans_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: OSError) -> None:
    target = tmp_path / "fail_fast.ts"
    orig = b"export const keep = 1;\n"
    target.write_bytes(orig)
    calls, sleeps = 0, []

    def broken_replace(_src: Any, _dst: Any) -> None:
        nonlocal calls
        calls += 1
        raise exc

    monkeypatch.setattr(os, "replace", broken_replace)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    with pytest.raises(type(exc)):
        _atomic_write_bytes(target, b"export const keep = 2;\n")
    assert calls == 1
    assert sleeps == []
    assert target.read_bytes() == orig
    assert list(tmp_path.glob(".suite_ts_mut_*.tmp")) == []


def test_atomic_write_bytes_exhausts_retries_propagates_and_cleans_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "exhausted.ts"
    orig = b"export const stable = true;\n"
    target.write_bytes(orig)
    calls, sleeps = 0, []

    def always_locked(_src: Any, _dst: Any) -> None:
        nonlocal calls
        calls += 1
        raise PermissionError("[WinError 5] Acesso negado")

    monkeypatch.setattr(os, "replace", always_locked)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    with pytest.raises(PermissionError):
        _atomic_write_bytes(target, b"export const stable = false;\n")
    attempts = getattr(ts_mutation_adapter, "_ATOMIC_RETRY_ATTEMPTS", None)
    assert isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 4
    assert calls == attempts
    assert len(sleeps) == attempts - 1
    assert all(delay > 0 for delay in sleeps)
    assert target.read_bytes() == orig
    assert list(tmp_path.glob(".suite_ts_mut_*.tmp")) == []


def test_restore_original_bytes_fallback_retries_write_bytes_and_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "restore_fallback.ts"
    orig = b"export const restored = true;\n"
    target.write_bytes(b"export const restored = false;\n")
    real_write_bytes, write_calls, in_fallback = Path.write_bytes, 0, False
    fallback_sleeps, logs = [], []

    def flaky_write_bytes(self: Path, data: bytes) -> int:
        nonlocal write_calls, in_fallback
        if self != target:
            return real_write_bytes(self, data)
        in_fallback = True
        write_calls += 1
        if write_calls <= 2:
            raise PermissionError("[WinError 5] write_bytes locked")
        return real_write_bytes(self, data)

    monkeypatch.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(PermissionError("[WinError 5] locked")))
    monkeypatch.setattr(Path, "write_bytes", flaky_write_bytes)
    monkeypatch.setattr(time, "sleep", lambda d: fallback_sleeps.append(d) if in_fallback else None)
    monkeypatch.setattr(ts_mutation_adapter, "append_diagnostic_log", lambda c, m: logs.append((c, m)))
    _restore_original_bytes(target, orig)
    assert target.read_bytes() == orig
    assert write_calls == 3
    assert len(fallback_sleeps) == 2
    assert fallback_sleeps[0] > 0
    assert fallback_sleeps[1] > fallback_sleeps[0]
    assert any(comp == "ts_mutation" and "Fallback" in msg for comp, msg in logs)
    assert list(tmp_path.glob(".suite_ts_mut_*.tmp")) == []


def test_restore_original_bytes_propagates_non_lock_failure_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "restore_fail.ts"
    target.write_bytes(b"mutated\n")
    real_write_bytes, write_calls = Path.write_bytes, 0
    sleeps, logs = [], []

    def broken_write_bytes(self: Path, data: bytes) -> int:
        nonlocal write_calls
        if self != target:
            return real_write_bytes(self, data)
        write_calls += 1
        raise OSError("disk full on write_bytes")

    monkeypatch.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(OSError("disk full on replace")))
    monkeypatch.setattr(Path, "write_bytes", broken_write_bytes)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(ts_mutation_adapter, "append_diagnostic_log", lambda c, m: logs.append((c, m)))
    with pytest.raises(OSError, match="disk full on write_bytes"):
        _restore_original_bytes(target, b"original\n")
    assert write_calls == 1
    assert sleeps == []
    assert any(comp == "ts_mutation" for comp, _ in logs)


def test_run_isolated_ts_mutation_trial_succeeds_under_transient_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "transient.ts"
    target.write_bytes(SAMPLE_MUTABLE_TS)
    real_replace, phase_failures = os.replace, 0
    sleeps: list[float] = []

    def transient_replace(src: Any, dst: Any) -> None:
        nonlocal phase_failures
        if phase_failures < 2:
            phase_failures += 1
            raise PermissionError("[WinError 5] Acesso negado")
        phase_failures = 0
        real_replace(src, dst)

    def kill_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> SimpleNamespace:
        assert argv == ["npm", "test"] and cwd == tmp_path.resolve() and timeout > 0 and "PATH" in env
        assert target.read_bytes() != SAMPLE_MUTABLE_TS
        return SimpleNamespace(returncode=1, stdout="1 failed", stderr="")

    monkeypatch.setattr(os, "replace", transient_replace)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    res = run_isolated_ts_mutation_trial(target, tmp_path, diff_lines={2}, runner=kill_runner, test_command=["npm", "test"])
    assert res["success"] is True
    assert res["error"] == ""
    assert res["mutants_tested"] >= 1
    assert res["killed"] >= 1
    assert res["survived"] == []
    assert target.read_bytes() == SAMPLE_MUTABLE_TS
    assert len(sleeps) == 4
    assert all(delay > 0 for delay in sleeps)
    assert list(tmp_path.glob(".suite_ts_mut_*.tmp")) == []


def test_run_isolated_ts_mutation_trial_persistent_write_lock_returns_error_without_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "locked_write.ts"
    target.write_bytes(SAMPLE_MUTABLE_TS)
    sleeps, logs = [], []
    restore_calls, runner_calls, real_restore = 0, 0, ts_mutation_adapter._restore_original_bytes

    def spy_restore(path: Path, orig_bytes: bytes) -> None:
        nonlocal restore_calls
        restore_calls += 1
        real_restore(path, orig_bytes)

    def spy_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> SimpleNamespace:
        nonlocal runner_calls
        runner_calls += 1
        return SimpleNamespace(returncode=1, stdout=f"{argv}:{cwd}:{timeout}:{bool(env)}", stderr="")

    monkeypatch.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(PermissionError("[WinError 5] write lock")))
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(ts_mutation_adapter, "_restore_original_bytes", spy_restore)
    monkeypatch.setattr(ts_mutation_adapter, "append_diagnostic_log", lambda c, m: logs.append((c, m)))
    res = run_isolated_ts_mutation_trial(target, tmp_path, diff_lines={2}, runner=spy_runner, test_command=["npm", "test"])
    assert res["success"] is False
    assert "Falha ao gravar mutante TS" in res["error"]
    assert res["mutants_tested"] == 0
    assert res["killed"] == 0
    assert res["survived"] == []
    assert restore_calls == 0
    assert runner_calls == 0
    assert target.read_bytes() == SAMPLE_MUTABLE_TS
    assert any(comp == "ts_mutation" for comp, _ in logs)
    assert list(tmp_path.glob(".suite_ts_mut_*.tmp")) == []


def test_run_isolated_ts_mutation_trial_persistent_restore_failure_returns_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "locked_restore.ts"
    target.write_bytes(SAMPLE_MUTABLE_TS)
    real_replace, real_write_bytes, replace_calls = os.replace, Path.write_bytes, 0
    sleeps, logs = [], []

    def fail_after_first_replace(src: Any, dst: Any) -> None:
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls == 1:
            real_replace(src, dst)
            return
        raise PermissionError("[WinError 5] persistent restore lock")

    def locked_write_bytes(self: Path, data: bytes) -> int:
        if self != target:
            return real_write_bytes(self, data)
        raise PermissionError("[WinError 5] persistent fallback lock")

    def kill_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> SimpleNamespace:
        assert argv == ["npm", "test"] and cwd == tmp_path.resolve() and timeout > 0 and "PATH" in env
        assert target.read_bytes() != SAMPLE_MUTABLE_TS
        return SimpleNamespace(returncode=1, stdout="1 failed", stderr="")

    monkeypatch.setattr(os, "replace", fail_after_first_replace)
    monkeypatch.setattr(Path, "write_bytes", locked_write_bytes)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(ts_mutation_adapter, "append_diagnostic_log", lambda c, m: logs.append((c, m)))
    res = run_isolated_ts_mutation_trial(target, tmp_path, diff_lines={2}, runner=kill_runner, test_command=["npm", "test"])
    assert res["success"] is False
    assert "Falha ao restaurar arquivo TS" in res["error"]
    assert any(comp == "ts_mutation" for comp, _ in logs)
    assert list(tmp_path.glob(".suite_ts_mut_*.tmp")) == []


def test_run_isolated_ts_mutation_trial_preserves_runner_runtime_error_and_restores(tmp_path: Path) -> None:
    target = tmp_path / "runtime_boom.ts"
    target.write_bytes(SAMPLE_MUTABLE_TS)

    def exploding_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> Any:
        assert argv and cwd and env and timeout > 0
        assert target.read_bytes() != SAMPLE_MUTABLE_TS
        raise RuntimeError("boom in runner")

    with pytest.raises(RuntimeError, match="boom in runner"):
        run_isolated_ts_mutation_trial(target, tmp_path, diff_lines={2}, runner=exploding_runner, test_command=["npm", "test"])
    assert target.read_bytes() == SAMPLE_MUTABLE_TS
    assert list(tmp_path.glob(".suite_ts_mut_*.tmp")) == []

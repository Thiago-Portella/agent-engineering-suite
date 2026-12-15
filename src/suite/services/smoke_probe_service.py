# Role: service
"""Serviço de fachada para smoke-probe isolado e gate estático repo-wide."""

from __future__ import annotations

import math
from typing import Any

MIN_SMOKE_TIMEOUT_SEC = 1.0
MAX_SMOKE_TIMEOUT_SEC = 120.0
_SMOKE_REQUIRED_KEYS = frozenset(
    {
        "ok",
        "executed",
        "exit_code",
        "command",
        "stdout_excerpt",
        "stderr_excerpt",
        "duration_ms",
        "isolated_cwd",
        "error",
    }
)


def _validate_timeout_sec(timeout_sec: float) -> float:
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise ValueError("timeout_sec deve ser número finito entre 1.0 e 120.0 segundos.")
    val = float(timeout_sec)
    if not math.isfinite(val) or val < MIN_SMOKE_TIMEOUT_SEC or val > MAX_SMOKE_TIMEOUT_SEC:
        raise ValueError(
            f"timeout_sec deve estar entre {MIN_SMOKE_TIMEOUT_SEC} e {MAX_SMOKE_TIMEOUT_SEC} segundos (recebido: {timeout_sec!r})."
        )
    return val


def run_smoke_probe(
    workspace: str = ".",
    *,
    cmd_override: str = "",
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    """Executa smoke-probe em diretório temporário isolado após validar o timeout."""
    timeout_val = _validate_timeout_sec(timeout_sec)
    ws = str(workspace).strip() or "."
    override = str(cmd_override or "")

    from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe

    raw = execute_isolated_smoke_probe(ws, cmd_override=override, timeout_sec=timeout_val)
    extra = {k: v for k, v in raw.items() if k not in _SMOKE_REQUIRED_KEYS}
    return {
        "ok": bool(raw.get("ok", False)),
        "executed": bool(raw.get("executed", False)),
        "exit_code": raw.get("exit_code"),
        "command": str(raw.get("command") or ""),
        "stdout_excerpt": str(raw.get("stdout_excerpt") or ""),
        "stderr_excerpt": str(raw.get("stderr_excerpt") or ""),
        "duration_ms": raw.get("duration_ms", 0),
        "isolated_cwd": str(raw.get("isolated_cwd") or ""),
        "error": str(raw.get("error") or ""),
        **extra,
    }


def run_repo_static_gate(workspace: str = ".", stack_id: str = "python") -> dict[str, Any]:
    """Executa análise estática/build repo-wide para a stack informada sem criar cache no repo."""
    norm_stack = str(stack_id or "").strip().lower()
    if not norm_stack:
        raise ValueError("stack_id não pode ser vazio.")
    ws = str(workspace).strip() or "."

    from suite.adapters.static_analysis_adapter import run_repo_static_checks

    return run_repo_static_checks(ws, norm_stack)

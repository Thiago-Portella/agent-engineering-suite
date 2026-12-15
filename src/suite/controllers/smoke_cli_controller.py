# Role: controller
"""Controlador CLI fino para o subcomando on-demand smoke-probe."""

from __future__ import annotations

import argparse
import json
from typing import Any

from suite.services.smoke_probe_service import run_smoke_probe


def register_smoke_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Registra o subcomando CLI 'smoke-probe' (exclusivo da CLI, fora do catálogo MCP)."""
    p_smoke = subparsers.add_parser(
        "smoke-probe",
        help="Executa smoke-probe isolado em diretório temporário sem mutar o workspace",
        allow_abbrev=False,
    )
    p_smoke.add_argument("--workspace", default=".", help="Diretório do workspace a inspecionar")
    p_smoke.add_argument(
        "--cmd",
        dest="smoke_cmd",
        default="",
        help="Comando explícito de smoke (sujeito à allowlist)",
    )
    p_smoke.add_argument("--timeout", type=float, default=15.0, help="Timeout em segundos (1.0 a 120.0)")
    p_smoke.add_argument("--json", action="store_true", help="Emite saída estruturada em JSON")


def _format_smoke_summary(payload: dict[str, Any]) -> str:
    status = "OK" if payload.get("ok") else "FAIL"
    exit_code = payload.get("exit_code")
    duration = payload.get("duration_ms", 0)
    cmd = payload.get("command") or "(auto)"
    lines = [f"[smoke-probe] {status} | exit_code={exit_code} | duration_ms={duration} | cmd={cmd}"]
    if payload.get("isolated_cwd"):
        lines.append(f"isolated_cwd: {payload['isolated_cwd']}")
    if payload.get("error"):
        lines.append(f"error: {payload['error']}")
    elif payload.get("stdout_excerpt"):
        lines.append(f"stdout: {payload['stdout_excerpt']}")
    return "\n".join(lines)


def dispatch_smoke_cli(args: argparse.Namespace) -> int | None:
    """Despacha 'smoke-probe' para smoke_probe_service; retorna None para outros comandos."""
    if getattr(args, "cmd", None) != "smoke-probe":
        return None
    cmd_override = str(getattr(args, "smoke_cmd", "") or "")

    as_json = bool(getattr(args, "json", False))
    try:
        payload = run_smoke_probe(
            workspace=str(getattr(args, "workspace", ".") or "."),
            cmd_override=cmd_override,
            timeout_sec=getattr(args, "timeout", 15.0),
        )
    except (ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_smoke_summary(payload))
    return 0 if payload.get("ok") else 1

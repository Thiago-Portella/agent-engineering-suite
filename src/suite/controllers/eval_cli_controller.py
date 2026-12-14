# Role: controller
"""Controlador CLI para os subcomandos on-demand eval-run e eval-score."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def register_eval_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Registra os subcomandos CLI 'eval-run' e 'eval-score' (exclusivos da CLI)."""
    p_run = subparsers.add_parser(
        "eval-run",
        help="Materializa cenários comportamentais V-31 e opcionalmente executa agente externo",
    )
    p_run.add_argument("--mode", choices=["prompt-pack", "command"], default="prompt-pack")
    p_run.add_argument("--agent-cmd", default="", help="Comando do agente com placeholder {scenario_dir}")
    p_run.add_argument(
        "--scenarios",
        nargs="+",
        action="extend",
        default=None,
        help="IDs ou padrões de bug (separados por vírgula ou múltiplos argumentos)",
    )
    p_run.add_argument("--run-id", default=None, help="Identificador explícito da execução")
    p_run.add_argument("--compare-to", default=None, help="run_id anterior para cálculo de delta")
    p_run.add_argument("--data-dir", default=None, help="Sobrescreve diretório base de dados do plugin")
    p_run.add_argument("--json", action="store_true", help="Emite saída estruturada em JSON")

    p_score = subparsers.add_parser(
        "eval-score",
        help="Avalia rubricas pytest de um diretório de execução e persiste scorecard JSON+Markdown",
    )
    p_score.add_argument("--run-dir", required=True, help="Diretório materializado pelo eval-run")
    p_score.add_argument("--run-id", default=None, help="Identificador explícito do scorecard")
    p_score.add_argument("--compare-to", default=None, help="run_id anterior para cálculo de delta")
    p_score.add_argument("--data-dir", default=None, help="Sobrescreve diretório base de dados do plugin")
    p_score.add_argument("--json", action="store_true", help="Emite saída estruturada em JSON")


def _parse_scenarios(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = [str(item) for item in raw]
    else:
        raise ValueError("--scenarios deve ser texto ou lista de textos.")
    parsed: list[str] = []
    for chunk in items:
        for token in chunk.split(","):
            cleaned = token.strip()
            if cleaned:
                parsed.append(cleaned)
    if not parsed:
        raise ValueError("Filtro --scenarios não pode ser vazio.")
    return parsed


def _format_human_summary(cmd: str, payload: dict[str, Any]) -> str:
    lines: list[str] = []
    scorecard = payload.get("scorecard")
    if isinstance(scorecard, dict):
        run_id = scorecard.get("run_id") or payload.get("run_id") or ""
        passed = scorecard.get("passed", 0)
        total = scorecard.get("total", 0)
        pass_rate = float(scorecard.get("pass_at_1", 0.0)) * 100.0
        reg_rate = float(scorecard.get("regression_rate", 0.0)) * 100.0
        lines.append(f"[{cmd}] run_id={run_id} | {passed}/{total} aprovados | pass@1={pass_rate:.1f}% | regressão={reg_rate:.1f}%")
        if payload.get("scorecard_json"):
            lines.append(f"Scorecard JSON: {payload['scorecard_json']}")
        if payload.get("scorecard_md"):
            lines.append(f"Scorecard MD:   {payload['scorecard_md']}")
        cmp_data = scorecard.get("comparison")
        if isinstance(cmp_data, dict):
            prev_id = cmp_data.get("previous_run_id", "")
            delta = float(cmp_data.get("delta_pass_at_1", 0.0)) * 100.0
            lines.append(f"Comparação vs {prev_id}: delta pass@1 = {delta:+.1f} pp")
        return "\n".join(lines)

    run_id = payload.get("run_id", "")
    run_dir = payload.get("run_dir", "")
    scenarios = payload.get("scenarios") or []
    lines.append(f"[{cmd}] run_id={run_id} | cenários={len(scenarios)} | dir={run_dir}")
    if run_dir:
        lines.append(f'Próximo passo: bin/suite-cli eval-score --run-dir "{run_dir}" --json')
    return "\n".join(lines)


def dispatch_eval_cli(args: argparse.Namespace) -> int | None:
    """Despacha 'eval-run' e 'eval-score' para eval_runner_service; retorna None para outros comandos."""
    cmd = getattr(args, "cmd", None) or getattr(args, "command", None)
    if cmd not in {"eval-run", "eval-score"}:
        return None

    as_json = bool(getattr(args, "json", False))
    raw_data_dir = getattr(args, "data_dir", None)
    data_dir = Path(raw_data_dir) if raw_data_dir else None

    try:
        from suite.services.eval_runner_service import run_eval, score_eval_run

        if cmd == "eval-run":
            payload = run_eval(
                mode=getattr(args, "mode", "prompt-pack"),
                agent_cmd=str(getattr(args, "agent_cmd", "") or ""),
                scenario_ids=_parse_scenarios(getattr(args, "scenarios", None)),
                run_id=getattr(args, "run_id", None),
                compare_to=getattr(args, "compare_to", None),
                data_dir=data_dir,
            )
        else:
            payload = score_eval_run(
                run_dir=getattr(args, "run_dir", ""),
                run_id=getattr(args, "run_id", None),
                compare_to=getattr(args, "compare_to", None),
                data_dir=data_dir,
            )
    except (ValueError, KeyError, OSError) as exc:
        print(json.dumps({"ok": False, "command": cmd, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_human_summary(cmd, payload))
    return 0 if payload.get("ok") else 1

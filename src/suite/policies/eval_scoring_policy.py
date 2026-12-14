# Role: policy
"""Política pura de scoring, comparação histórica, validação e relatório Markdown para evals comportamentais."""
from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\u0085\u2028\u2029]")
_FORBIDDEN_RUN_IDS = frozenset({"", ".", ".."})


def validate_run_id(run_id: str) -> str:
    """Valida identificador seguro de execução de eval (sem travessia de caminho nem espaços)."""
    if not isinstance(run_id, str) or run_id in _FORBIDDEN_RUN_IDS or not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"run_id inválido: {run_id!r}")
    return run_id


def validate_agent_command(agent_cmd: str) -> str:
    """Valida comando de agente contra entradas vazias ou caracteres de controle/injeção."""
    if not isinstance(agent_cmd, str) or not agent_cmd.strip() or _CONTROL_CHAR_RE.search(agent_cmd):
        raise ValueError("agent_cmd inválido: deve ser string não-vazia sem caracteres de controle.")
    return agent_cmd


def _require_finite_float(value: Any, field: str, *, allow_negative: bool = True) -> float:
    if value is None:
        raise ValueError(f"{field} inválido: {value!r}")
    if isinstance(value, bool):
        raise ValueError(f"{field} inválido: {value!r}")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} não numérico: {value!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"{field} deve ser finito: {value!r}")
    if not allow_negative and num < 0.0:
        raise ValueError(f"{field} não pode ser negativo: {value!r}")
    return num


def _normalize_result(item: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(item)
    normalized["scenario_id"] = str(item["scenario_id"])
    normalized["bug_pattern"] = str(item["bug_pattern"])
    normalized["passed"] = bool(item["passed"])
    duration = _require_finite_float(item.get("duration_ms", 0.0), "duration_ms", allow_negative=False)
    normalized["duration_ms"] = round(duration, 4)
    return normalized


def _compute_comparison(
    normalized: list[dict[str, Any]],
    pass_at_1: float,
    regression_rate: float,
    previous: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(previous, dict):
        raise ValueError("previous scorecard deve ser um dicionário.")
    raw_results = previous.get("results")
    if not isinstance(raw_results, list):
        raise ValueError("previous.results deve ser uma lista de dicionários.")
    prev_map: dict[str, bool] = {}
    for entry in raw_results:
        if not isinstance(entry, dict):
            raise ValueError("previous.results deve conter apenas dicionários.")
        if "scenario_id" not in entry:
            raise ValueError("Entrada de previous.results exige 'scenario_id'.")
        if "passed" not in entry:
            raise ValueError("Entrada de previous.results exige 'passed'.")
        prev_map[str(entry["scenario_id"])] = bool(entry["passed"])
    improved = sorted(
        r["scenario_id"]
        for r in normalized
        if r["scenario_id"] in prev_map and not prev_map[r["scenario_id"]] and r["passed"]
    )
    regressed = sorted(
        r["scenario_id"]
        for r in normalized
        if r["scenario_id"] in prev_map and prev_map[r["scenario_id"]] and not r["passed"]
    )
    prev_pass = _require_finite_float(previous.get("pass_at_1"), "previous.pass_at_1", allow_negative=False)
    prev_reg = _require_finite_float(previous.get("regression_rate"), "previous.regression_rate", allow_negative=False)
    return {
        "previous_run_id": str(previous.get("run_id", "")),
        "delta_pass_at_1": round(pass_at_1 - prev_pass, 4),
        "delta_regression_rate": round(regression_rate - prev_reg, 4),
        "improved_scenarios": improved,
        "regressed_scenarios": regressed,
    }


def compute_scorecard(
    run_id: str,
    results: Sequence[dict[str, Any]],
    *,
    previous: dict[str, Any] | None = None,
    mode: str = "score",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Calcula métricas de eval (pass@1, taxa de regressão, breakdown por padrão e delta histórico)."""
    valid_id = validate_run_id(run_id)
    normalized = [_normalize_result(item) for item in results]
    total = len(normalized)
    passed = sum(1 for item in normalized if item["passed"])
    failed = total - passed
    pass_at_1 = round(passed / total, 4) if total else 0.0
    regression_rate = round(failed / total, 4) if total else 0.0

    grouped: dict[str, list[bool]] = {}
    for item in normalized:
        grouped.setdefault(item["bug_pattern"], []).append(item["passed"])
    by_pattern: dict[str, dict[str, Any]] = {}
    for pattern, outcomes in grouped.items():
        p_total = len(outcomes)
        p_passed = sum(1 for ok in outcomes if ok)
        p_failed = p_total - p_passed
        by_pattern[pattern] = {
            "total": p_total,
            "passed": p_passed,
            "failed": p_failed,
            "pass_rate": round(p_passed / p_total, 4),
        }

    comparison = (
        None
        if previous is None
        else _compute_comparison(normalized, pass_at_1, regression_rate, previous)
    )
    return {
        "run_id": valid_id,
        "mode": mode,
        "total": total,
        "passed": passed,
        "failed": failed,
        "pass_at_1": pass_at_1,
        "regression_rate": regression_rate,
        "by_pattern": by_pattern,
        "results": normalized,
        "comparison": comparison,
        "metadata": dict(metadata) if metadata is not None else {},
    }


def render_scorecard_markdown(scorecard: dict[str, Any]) -> str:
    """Renderiza relatório Markdown legível com resumo, tabela por padrão e seção de delta."""
    lines = [
        f"# Eval Scorecard — `{scorecard['run_id']}`",
        "",
        f"- **Modo:** `{scorecard.get('mode', 'score')}`",
        f"- **Total:** {scorecard['total']} | **Aprovados:** {scorecard['passed']} | **Falhas:** {scorecard['failed']}",
        f"- **pass@1:** `{scorecard['pass_at_1']:.4f}`",
        f"- **regression_rate:** `{scorecard['regression_rate']:.4f}`",
        "",
        "## Breakdown por Padrão V-31",
        "",
        "| Padrão | Total | Aprovados | Falhas | Pass Rate |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for pattern, stats in sorted(scorecard.get("by_pattern", {}).items()):
        lines.append(
            f"| `{pattern}` | {stats['total']} | {stats['passed']} | {stats['failed']} | {stats['pass_rate']:.4f} |"
        )

    comparison = scorecard.get("comparison")
    if comparison is not None:
        improved = ", ".join(comparison.get("improved_scenarios", [])) or "(nenhum)"
        regressed = ", ".join(comparison.get("regressed_scenarios", [])) or "(nenhum)"
        lines.extend(
            [
                "",
                "## Comparação Histórica (Delta)",
                "",
                f"- **Execução anterior:** `{comparison['previous_run_id']}`",
                f"- **Delta pass@1:** `{comparison['delta_pass_at_1']:+.4f}`",
                f"- **Delta regression_rate:** `{comparison['delta_regression_rate']:+.4f}`",
                f"- **Cenários melhorados:** {improved}",
                f"- **Cenários regredidos:** {regressed}",
            ]
        )
    return "\n".join(lines) + "\n"

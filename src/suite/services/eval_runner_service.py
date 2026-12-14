# Role: service
"""Serviço de orquestração do harness de evals comportamentais (eval-run e eval-score)."""
from __future__ import annotations

from typing import Any

from suite.adapters.eval_workspace_adapter import (
    execute_agent_command,
    execute_scenario_rubric,
    generate_eval_run_id,
    load_eval_manifest,
    load_previous_scorecard,
    materialize_eval_run,
    persist_scorecard,
)
from suite.policies.eval_scenarios_catalog import list_eval_scenarios
from suite.policies.eval_scoring_policy import (
    compute_scorecard,
    render_scorecard_markdown,
    validate_agent_command,
    validate_run_id,
)

_VALID_RUN_MODES = frozenset({"prompt-pack", "command"})


def _compose_error_excerpt(agent_rc: int, agent_err: str, rubric_err: str) -> str:
    parts: list[str] = []
    if agent_rc != 0:
        detail = f"agent_exit={agent_rc}: {agent_err}" if agent_err else f"agent_exit={agent_rc}"
        parts.append(detail)
    if rubric_err:
        parts.append(rubric_err)
    return " | ".join(parts)


def run_eval(
    mode: str,
    *,
    scenario_ids: list[str] | None = None,
    agent_cmd: str = "",
    data_dir: Any = None,
    run_id: str | None = None,
    compare_to: Any = None,
    runner: Any = None,
) -> dict[str, Any]:
    """Materializa um eval run e, em mode='command', executa o agente, rubricas e persiste o scorecard."""
    if mode not in _VALID_RUN_MODES:
        raise ValueError(f"Modo inválido para eval-run: {mode!r}. Use 'prompt-pack' ou 'command'.")

    clean_agent_cmd = validate_agent_command(agent_cmd) if mode == "command" else ""
    effective_run_id = validate_run_id(run_id) if run_id is not None else generate_eval_run_id("eval")
    scenarios = list_eval_scenarios(scenario_ids)
    manifest = materialize_eval_run(effective_run_id, scenarios, mode, data_dir=data_dir)

    if mode == "prompt-pack":
        return {
            "ok": True,
            "mode": "prompt-pack",
            "run_id": effective_run_id,
            "run_dir": manifest["run_dir"],
            "manifest_path": manifest["manifest_path"],
            "scenarios": manifest["scenarios"],
        }

    results: list[dict[str, Any]] = []
    for entry in manifest["scenarios"]:
        agent_rc, agent_err = execute_agent_command(
            entry["scenario_dir"],
            clean_agent_cmd,
            str(entry.get("prompt") or ""),
            runner=runner,
        )
        passed, exit_code, duration_ms, rubric_err = execute_scenario_rubric(
            entry["scenario_dir"],
            runner=runner,
        )
        results.append(
            {
                "scenario_id": str(entry["scenario_id"]),
                "bug_pattern": str(entry["bug_pattern"]),
                "passed": bool(passed),
                "exit_code": int(exit_code),
                "duration_ms": float(duration_ms),
                "agent_exit_code": int(agent_rc),
                "error": _compose_error_excerpt(agent_rc, agent_err, rubric_err),
            }
        )

    previous = load_previous_scorecard(effective_run_id, compare_to=compare_to, data_dir=data_dir)
    scorecard = compute_scorecard(effective_run_id, results, previous=previous, mode="command")
    markdown = render_scorecard_markdown(scorecard)
    json_path, md_path = persist_scorecard(scorecard, markdown, data_dir=data_dir)
    return {
        "ok": True,
        "mode": "command",
        "run_id": effective_run_id,
        "run_dir": manifest["run_dir"],
        "manifest_path": manifest["manifest_path"],
        "scenarios": manifest["scenarios"],
        "scorecard": scorecard,
        "scorecard_json": json_path,
        "scorecard_md": md_path,
    }


def score_eval_run(
    run_dir: Any,
    *,
    data_dir: Any = None,
    run_id: str | None = None,
    compare_to: Any = None,
    runner: Any = None,
) -> dict[str, Any]:
    """Avalia um eval run já materializado rodando as rubricas pytest e persistindo o scorecard."""
    manifest = load_eval_manifest(run_dir)
    if run_id is not None:
        effective_run_id = validate_run_id(run_id)
    else:
        raw_manifest_id = str(manifest.get("run_id") or "").strip()
        effective_run_id = validate_run_id(raw_manifest_id) if raw_manifest_id else generate_eval_run_id("score")

    results: list[dict[str, Any]] = []
    for entry in manifest["scenarios"]:
        passed, exit_code, duration_ms, rubric_err = execute_scenario_rubric(
            entry["scenario_dir"],
            runner=runner,
        )
        results.append(
            {
                "scenario_id": str(entry["scenario_id"]),
                "bug_pattern": str(entry["bug_pattern"]),
                "passed": bool(passed),
                "exit_code": int(exit_code),
                "duration_ms": float(duration_ms),
                "error": rubric_err,
            }
        )

    previous = load_previous_scorecard(effective_run_id, compare_to=compare_to, data_dir=data_dir)
    scorecard = compute_scorecard(effective_run_id, results, previous=previous, mode="score")
    markdown = render_scorecard_markdown(scorecard)
    json_path, md_path = persist_scorecard(scorecard, markdown, data_dir=data_dir)
    return {
        "ok": True,
        "mode": "score",
        "run_id": effective_run_id,
        "run_dir": manifest["run_dir"],
        "scorecard": scorecard,
        "scorecard_json": json_path,
        "scorecard_md": md_path,
    }

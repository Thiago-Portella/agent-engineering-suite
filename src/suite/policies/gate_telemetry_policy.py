# Role: policy
"""Política pura de classificação e sumarização determinística de bloqueios de gates."""

from __future__ import annotations

import re
from typing import Any

VALID_GATE_STAGES: frozenset[str] = frozenset({"pre_tool", "stop", "verify", "review_verdict", "PreToolUse", "Stop"})

_STAGE_ALIASES: dict[str, str] = {
    "pretooluse": "PreToolUse",
    "pre_tool": "PreToolUse",
    "pre-tool": "PreToolUse",
    "stop": "Stop",
    "verify": "verify",
    "review_verdict": "review_verdict",
    "review-verdict": "review_verdict",
}

_SAFE_TOKEN_RE = re.compile(r"[^a-z0-9]+")

_STAGE_RULES: dict[str, tuple[tuple[tuple[str, ...], str], ...]] = {
    "PreToolUse": (
        (("presence", "mesh", "pendente", "contatar"), "presence_mesh"),
        (("sub_orchestrator_max_depth", "max_depth=1", "sub-orchestrator recursion"), "sub_orchestrator_max_depth"),
        (("orchestrator", "mcp", "servidor externo"), "orchestrator_mcp_guard"),
        (("readonly", "read-only", "somente-leitura", "sandbox"), "readonly_sandbox"),
        (("red_green", "red-green", "tdd", "failing test"), "red_green_lock"),
        (("role:", "250", "350", "500", "tautológ", "rasa", "mock", "genérico", "generico", "utils", "helpers", "ast", "u7", "except", "noqa", "type: ignore", "skip", "xfail"), "code_hygiene_u7_ast"),
    ),
    "Stop": (
        (("presence-mesh", "presence", "handshake", "pendente — obrigatório contatar"), "presence_mesh"),
        (("tmp", "higiene", "disk", "lixo", "sujo no disco"), "disk_hygiene"),
        (("dirty", "verify", "verificação", "verificacao", "testes pendentes"), "dirty_or_unverified"),
        (("review", "revisão", "revisao", "spec-reviewer", "security-reviewer", "approved"), "missing_reviews"),
        (("math", "critério", "criterio", "lacuna", "gap", "vision", "verifications", "módulo", "modulo"), "project_math_gates"),
        (("mvi", "session", "sessão", "sessao", "bundle", "project.db"), "mvi_stop_guard"),
    ),
    "verify": (
        (("verify_cmd", "comando inválido", "comando invalido", "proibido"), "verify_cmd_invalid"),
        (("zero-test", "zero test", "0 test", "nenhum teste"), "zero_test_pass"),
        (("mutante", "mutant", "mutation"), "mutants_survived"),
        (("novo módulo", "novo modulo", "untested", "sem teste"), "untested_new_module"),
        (("diff-coverage", "diff_coverage", "cobertura"), "diff_coverage_low"),
        (("static", "ruff", "mypy", "flake8", "clippy", "eslint", "tsc", "analise estatica", "análise estática"), "static_analysis_failed"),
        (("smoke", "smoke-probe", "smoke_probe"), "smoke_failed"),
    ),
    "review_verdict": (
        (("spoof", "actual_role", "claimed_role", "identidade", "session"), "anti_spoofing"),
        (("rejected", "rejeitad"), "verdict_rejected"),
        (("evidence", "evidência", "evidencia", "verifications", "math", "critério", "criterio", "ref"), "evidence_or_math_gate"),
    ),
}

_DEFAULT_RULE_BY_STAGE: dict[str, str] = {
    "PreToolUse": "pre_tool_blocked",
    "Stop": "stop_blocked",
    "verify": "suite_failed",
    "review_verdict": "review_rejected",
}


def _slugify(value: Any, fallback: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", str(value or "").strip().lower()).strip("_")
    return cleaned or fallback


def _normalize_stage(gate_stage: Any) -> str:
    raw = str(gate_stage or "").strip()
    lowered = raw.lower()
    if lowered in _STAGE_ALIASES:
        return _STAGE_ALIASES[lowered]
    return _slugify(raw, "PreToolUse")


def classify_gate_block(gate_stage: str, reason: str, outcome: str = "blocked") -> tuple[str, str, str]:
    """Normaliza estágio/outcome e classifica deterministicamente o motivo em (gate_stage, rule_code, outcome)."""
    stage = _normalize_stage(gate_stage)
    norm_outcome = _slugify(outcome, "blocked")
    if stage == "review_verdict" and norm_outcome == "rejected":
        return stage, "verdict_rejected", norm_outcome
    low_reason = str(reason or "").lower()
    if stage in VALID_GATE_STAGES:
        for keywords, rule_code in _STAGE_RULES.get(stage, ()):
            if any(token in low_reason for token in keywords):
                return stage, rule_code, norm_outcome
    return stage, _DEFAULT_RULE_BY_STAGE.get(stage, f"{_slugify(stage, 'gate')}_blocked"), norm_outcome


def summarize_gate_telemetry(rows: list[dict[str, Any]], *, top_limit: int = 8) -> dict[str, Any]:
    """Agrega contadores de gate_telemetry por estágio e retorna top_rules ordenado deterministicamente."""
    if not rows:
        return {"total_blocks": 0, "by_stage": {}, "top_rules": []}
    total_blocks = 0
    by_stage: dict[str, int] = {}
    normalized: list[dict[str, Any]] = []
    for row in rows:
        hits = max(0, int(row.get("hit_count", 0) or 0))
        if hits == 0:
            continue
        raw_stage = str(row.get("gate_stage") or "").strip()
        stage = _normalize_stage(raw_stage) if raw_stage in VALID_GATE_STAGES else raw_stage
        rule_code = str(row.get("rule_code") or "").strip()
        outcome = str(row.get("outcome") or "blocked").strip() or "blocked"
        total_blocks += hits
        by_stage[stage] = by_stage.get(stage, 0) + hits
        normalized.append({"gate_stage": stage, "rule_code": rule_code, "outcome": outcome, "hit_count": hits})
    ordered = sorted(
        normalized,
        key=lambda item: (-int(item["hit_count"]), str(item["gate_stage"]), str(item["rule_code"]), str(item["outcome"])),
    )
    bounded = ordered[: max(0, top_limit)]
    return {"total_blocks": total_blocks, "by_stage": dict(sorted(by_stage.items())), "top_rules": bounded}

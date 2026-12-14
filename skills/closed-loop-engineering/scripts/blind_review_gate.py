# Role: controller
"""Workflow nativo run_workflow para Invocação Cega Mecânica de encerramento de Spec.

Schema esperado em ``args`` (whitelist estrita — campos extras são ignorados):
- ``workspace`` (str): caminho absoluto do workspace (fallback: WORKSPACES[0]).
- ``spec_id`` (str): identificador da spec em ``.agents/project.db``.
- ``run_verify`` (bool, opcional): quando ``True``, executa Fase 1 ``test-engineer`` antes dos revisores.
"""

from __future__ import annotations

import json
import re
from typing import Any

REVIEWERS: tuple[str, str] = ("spec-reviewer", "security-reviewer")
_VALID_VERDICTS: frozenset[str] = frozenset({"APPROVED", "REJECTED"})
_SPEC_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

VERIFY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "failed"]},
        "exit_code": {"type": "integer"},
        "summary": {"type": "string"},
    },
    "required": ["status", "summary"],
}

REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["APPROVED", "REJECTED"]},
        "summary": {"type": "string"},
        "blocking_issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["verdict", "summary"],
}


def _normalize_output(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    raise TypeError(f"Retorno do revisor deve ser objeto JSON, recebido: {type(raw).__name__}")


def _build_blind_prompt(role: str, workspace: str, spec_id: str) -> str:
    if role == "spec-reviewer":
        return (
            f"Auditoria adversarial cega da Spec `{spec_id}` no workspace `{workspace}`.\n"
            "Inspecione `.agents/project.db` via `project_query` (somente leitura) e os arquivos reais em disco "
            "para tentar reprovar a entrega. Registre o veredito via `record_review_verdict` com `evidence` e "
            "`verifications` físicas reais, e retorne JSON conforme REVIEW_SCHEMA."
        )
    return (
        f"Auditoria cega independente de segurança, corretude lógica e desempenho da Spec `{spec_id}` "
        f"no workspace `{workspace}`.\n"
        "Inspecione as alterações reais em disco e `.agents/project.db` em modo somente leitura, "
        "registre o veredito via `record_review_verdict` e retorne JSON conforme REVIEW_SCHEMA."
    )


_raw_args = globals().get("args")
_raw_args = _raw_args if isinstance(_raw_args, dict) else {}
_ws_list = globals().get("WORKSPACES")
_fallback_ws = _ws_list[0] if isinstance(_ws_list, list) and _ws_list else ""
_raw_ws = _raw_args.get("workspace") if _raw_args.get("workspace") is not None else _fallback_ws
if not isinstance(_raw_ws, str) or not _raw_ws.strip():
    raise ValueError("args['workspace'] é obrigatório para blind_review_gate.py.")
if any(ord(ch) < 32 or ord(ch) == 127 or ch in {"\u0085", "\u2028", "\u2029"} for ch in _raw_ws):
    raise ValueError("args['workspace'] não pode conter quebras de linha ou caracteres de controle.")
_workspace = _raw_ws.strip()
_raw_spec_id = _raw_args.get("spec_id")
if not isinstance(_raw_spec_id, str) or not _SPEC_ID_RE.fullmatch(_raw_spec_id):
    raise ValueError("args['spec_id'] deve casar com ^[A-Za-z0-9._-]+$ sem espaços ou caracteres de controle.")
_spec_id = _raw_spec_id
_run_verify = _raw_args.get("run_verify") is True

_errors: list[str] = []
_blocking_issues: list[str] = []
_verify_ok = True

if _run_verify:
    phase("Verify")
    try:
        _verify_raw = await agent(
            prompt=(
                f"Execute a certificação completa (`verify_full_suite` / `bin/suite-cli verify`) "
                f"da Spec `{_spec_id}` no workspace `{_workspace}` e retorne JSON conforme VERIFY_SCHEMA."
            ),
            schema=VERIFY_SCHEMA,
            role="test-engineer",
            type_name="test-engineer",
            workspace="inherit",
            model="inherit",
        )
        _verify_data = _normalize_output(_verify_raw)
        _v_status = str(_verify_data.get("status") or "").strip().lower()
        _has_code = "exit_code" in _verify_data
        _v_code = _verify_data.get("exit_code")
        _code_ok = (not _has_code) or (type(_v_code) is int and _v_code == 0)
        if _v_status != "ok" or not _code_ok:
            _verify_ok = False
            _detail = _verify_data.get("summary") or f"status={_v_status!r}, exit_code={_v_code!r}"
            _blocking_issues.append(f"verify: {_detail}")
    except Exception as exc:
        _verify_ok = False
        _err = f"test-engineer: {type(exc).__name__}: {exc}"
        log(f"[blind_review_gate] Falha na fase Verify: {_err}")
        _errors.append(_err)


async def _run_reviewer(role: str) -> dict[str, Any]:
    prompt = _build_blind_prompt(role, _workspace, _spec_id)
    try:
        raw_out = await agent(
            prompt=prompt,
            schema=REVIEW_SCHEMA,
            role=role,
            type_name=role,
            workspace="inherit",
            model="inherit",
        )
        data = _normalize_output(raw_out)
        verdict = str(data.get("verdict") or "").strip().upper()
        if verdict not in _VALID_VERDICTS:
            raise ValueError(f"Veredito inválido: {verdict!r}")
        raw_issues = data.get("blocking_issues", [])
        if not isinstance(raw_issues, list) or not all(isinstance(i, str) for i in raw_issues):
            raise TypeError(f"blocking_issues deve ser lista de strings, recebido: {type(raw_issues).__name__}")
        issues = [i.strip() for i in raw_issues if i.strip()]
        return {"role": role, "verdict": verdict, "blocking_issues": issues, "error": None}
    except Exception as exc:
        err = f"{role}: {type(exc).__name__}: {exc}"
        log(f"[blind_review_gate] Falha isolada em {role}: {err}")
        return {"role": role, "verdict": "ERROR", "blocking_issues": [], "error": err}


if not _verify_ok:
    _spec_verdict = "SKIPPED_VERIFY_FAILED"
    _security_verdict = "SKIPPED_VERIFY_FAILED"
    _approved_all = False
else:
    phase("Blind Review")
    _outcomes = await parallel(REVIEWERS, _run_reviewer)
    _verdicts: dict[str, str] = {}
    for _item in _outcomes:
        _verdicts[_item["role"]] = _item["verdict"]
        _blocking_issues.extend(_item["blocking_issues"])
        if _item["error"]:
            _errors.append(_item["error"])
    _spec_verdict = _verdicts.get("spec-reviewer", "ERROR")
    _security_verdict = _verdicts.get("security-reviewer", "ERROR")
    _approved_all = (
        _verify_ok
        and _spec_verdict == "APPROVED"
        and _security_verdict == "APPROVED"
        and not _blocking_issues
        and not _errors
    )

result: dict[str, Any] = {
    "workspace": _workspace,
    "spec_id": _spec_id,
    "verify_ok": _verify_ok,
    "spec_verdict": _spec_verdict,
    "security_verdict": _security_verdict,
    "approved_all": _approved_all,
    "blocking_issues": _blocking_issues,
    "errors": _errors,
}
print(json.dumps(result, ensure_ascii=False))

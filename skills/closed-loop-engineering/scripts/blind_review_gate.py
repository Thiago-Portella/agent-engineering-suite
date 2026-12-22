# Role: controller
"""Workflow nativo run_workflow para Invocação Cega Mecânica de encerramento de Spec.

Schema esperado em ``args`` (whitelist estrita — campos extras são ignorados):
- ``workspace`` (str): caminho absoluto do workspace (fallback: WORKSPACES[0]).
- ``spec_id`` (str): identificador da spec em ``.agents/project.db``.
- ``run_verify`` (bool, opcional): quando ``True``, executa Fase 1 ``test-engineer`` antes dos revisores.
- ``skip_approved`` (bool, opcional, default ``True``): quando ``True`` e ``reviewers`` omitido, pula revisores já aprovados em ``gate_status``.
- ``reviewers`` (list[str], opcional): subconjunto explícito de ``REVIEWERS`` a executar.
- ``conv_id`` (str, opcional): ID da sessão raiz para consultar ``gate_status`` (nunca enviado aos revisores).
"""

from __future__ import annotations

import inspect
import json
import os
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


def _parse_skip_approved(raw_args: dict[str, Any]) -> bool:
    raw = raw_args.get("skip_approved")
    if raw is None:
        return True
    if not isinstance(raw, bool):
        raise ValueError("args['skip_approved'] deve ser booleano.")
    return raw


def _parse_explicit_reviewers(raw_args: dict[str, Any]) -> tuple[str, ...] | None:
    raw = raw_args.get("reviewers")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("args['reviewers'] deve ser uma lista não vazia de papéis válidos.")
    selected: list[str] = []
    for item in raw:
        if not isinstance(item, str) or item.strip() not in REVIEWERS:
            raise ValueError(f"Revisor inválido em args['reviewers']: {item!r}. Permitidos: {list(REVIEWERS)}.")
        role = item.strip()
        if role not in selected:
            selected.append(role)
    return tuple(selected)


def _resolve_conv_id(raw_args: dict[str, Any]) -> str:
    raw = raw_args.get("conv_id")
    if raw is not None:
        if not isinstance(raw, str) or not _SPEC_ID_RE.fullmatch(raw):
            raise ValueError("args['conv_id'] deve casar com ^[A-Za-z0-9._-]+$ sem espaços ou caracteres de controle.")
        if raw.lower() != "default":
            return raw
    for candidate in (
        os.environ.get("AGY_CONVERSATION_ID"),
        globals().get("CONVERSATION_ID"),
        os.environ.get("AGY_SESSION_ID"),
        os.environ.get("CONVERSATION_ID"),
    ):
        if isinstance(candidate, str) and candidate.lower() != "default" and _SPEC_ID_RE.fullmatch(candidate):
            return candidate
    return ""


def _matches_pending_role(entry: str, role: str) -> bool:
    norm = entry.strip().lower()
    return norm == role or norm.startswith((f"{role} ", f"{role}(", f"{role}:"))


async def _detect_already_approved(workspace: str, conv_id: str = "") -> list[str]:
    call_tool_fn = globals().get("call_tool")
    if not callable(call_tool_fn):
        return []
    try:
        gs_payload: dict[str, Any] = {"workspace": workspace}
        if conv_id:
            gs_payload["conv_id"] = conv_id
        raw = call_tool_fn("gate_status", gs_payload)
        if inspect.isawaitable(raw):
            raw = await raw
        data = _normalize_output(raw)
        if data.get("requires_reviews") is False or data.get("conv_id_warning"):
            return []
        receipt = data.get("verify_receipt")
        if isinstance(receipt, dict):
            verified_clean = receipt.get("valid") is True and data.get("dirty_code") is not True
        else:
            verified_clean = data.get("dirty_code") is False
        if not verified_clean:
            return []
        raw_pending = data.get("pending_reviews")
        if not isinstance(raw_pending, list) or not all(isinstance(x, str) for x in raw_pending):
            return []
        pending_roles: set[str] = set()
        for entry in raw_pending:
            matched = [r for r in REVIEWERS if _matches_pending_role(entry, r)]
            if not matched:
                return []
            pending_roles.update(matched)
        return [role for role in REVIEWERS if role not in pending_roles]
    except Exception as exc:
        log(f"[blind_review_gate] Falha ao consultar gate_status (fallback fail-closed): {type(exc).__name__}: {exc}")
        return []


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
_skip_approved = _parse_skip_approved(_raw_args)
_explicit_reviewers = _parse_explicit_reviewers(_raw_args)
_conv_id = _resolve_conv_id(_raw_args)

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


_skipped_approved: list[str] = []

if not _verify_ok:
    _spec_verdict = "SKIPPED_VERIFY_FAILED"
    _security_verdict = "SKIPPED_VERIFY_FAILED"
    _approved_all = False
else:
    phase("Blind Review")
    if _explicit_reviewers is not None:
        _target_roles = _explicit_reviewers
        _reviewers_to_run = _explicit_reviewers
    else:
        _target_roles = REVIEWERS
        if _skip_approved:
            _skipped_approved = await _detect_already_approved(_workspace, _conv_id)
        _reviewers_to_run = tuple(r for r in REVIEWERS if r not in _skipped_approved)

    if _skipped_approved:
        log(f"[blind_review_gate] Pulando revisores já aprovados em gate_status: {_skipped_approved}")
    _verdicts: dict[str, str] = {r: "APPROVED" for r in _skipped_approved}
    if _reviewers_to_run:
        _outcomes = await parallel(_reviewers_to_run, _run_reviewer)
        for _item in _outcomes:
            _verdicts[_item["role"]] = _item["verdict"]
            _blocking_issues.extend(_item["blocking_issues"])
            if _item["error"]:
                _errors.append(_item["error"])

    for _role in REVIEWERS:
        if _role not in _verdicts:
            _verdicts[_role] = "SKIPPED" if _role not in _target_roles else "ERROR"

    _spec_verdict = _verdicts["spec-reviewer"]
    _security_verdict = _verdicts["security-reviewer"]
    _approved_all = (
        _verify_ok
        and all(_verdicts[r] == "APPROVED" for r in _target_roles)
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
    "skipped_already_approved": _skipped_approved,
    "blocking_issues": _blocking_issues,
    "errors": _errors,
}
print(json.dumps(result, ensure_ascii=False))

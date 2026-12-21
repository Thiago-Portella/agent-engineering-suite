# Role: controller
"""Workflow nativo run_workflow para auditoria/descoberta em leque (fan-out) somente leitura.

Schema esperado em ``args``:
- ``workspace`` (str): caminho absoluto do workspace (fallback: WORKSPACES[0]).
- ``goal`` (str): objetivo da auditoria/inspeção.
- ``partitions`` (list[str | dict]): arquivos, diretórios ou partições a inspecionar em paralelo.
- ``model`` (str, opcional): modelo dos scouts (default: ``"flash"``).
- ``max_concurrency`` (int, opcional): concorrência máxima por lote (default: ``8``, teto: ``12``).
- ``checklist`` (str | list[str], opcional): itens forenses injetados no prompt global de todas as partições.
"""

from __future__ import annotations

import json
from typing import Any

DEFAULT_MAX_CONCURRENCY = 8
MAX_CONCURRENCY_CEILING = 12  # Teto seguro abaixo de _MAX_CONCURRENT_CONNS (16) do servidor IPC de hooks.

AUDIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["clean", "findings"]},
        "has_findings": {"type": "boolean"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "severity": {"type": "string"},
                    "message": {"type": "string"},
                    "category": {"type": "string"},
                    "symbol": {"type": "string"},
                    "evidence": {"type": "string"},
                    "recommendation": {"type": "string"},
                },
                "required": ["message"],
            },
        },
    },
    "required": ["has_findings", "findings"],
}


def _resolve_max_concurrency(raw: Any) -> int:
    if raw is None:
        return DEFAULT_MAX_CONCURRENCY
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError(f"args['max_concurrency'] deve ser um inteiro positivo, recebido: {raw!r}")
    return min(raw, MAX_CONCURRENCY_CEILING)


_OPTIONAL_FINDING_FIELDS: tuple[str, ...] = ("category", "symbol", "evidence", "recommendation")


def _resolve_checklist(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError("args['checklist'] deve ser uma string não vazia quando informado.")
        return [cleaned]
    if isinstance(raw, list):
        if not raw:
            raise ValueError("args['checklist'] não pode ser uma lista vazia.")
        items: list[str] = []
        for idx, item in enumerate(raw):
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"args['checklist'][{idx}] deve ser uma string não vazia, recebido: {item!r}")
            items.append(item.strip())
        return items
    raise ValueError(f"args['checklist'] deve ser str ou list[str], recebido: {type(raw).__name__}")


def _normalize_finding(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise TypeError(f"Item de 'findings' deve ser objeto JSON, recebido: {type(item).__name__}")
    normalized: dict[str, Any] = {k: v for k, v in item.items() if k not in _OPTIONAL_FINDING_FIELDS}
    for field in _OPTIONAL_FINDING_FIELDS:
        raw_val = item.get(field)
        if isinstance(raw_val, str):
            cleaned = raw_val.strip()
            if cleaned:
                normalized[field] = cleaned
    return normalized


def _normalize_output(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    raise TypeError(f"Retorno do scout deve ser objeto JSON, recebido: {type(raw).__name__}")


def _partition_label(partition: Any) -> str:
    if isinstance(partition, str):
        return partition.strip()
    if isinstance(partition, dict):
        return str(partition.get("name") or partition.get("path") or json.dumps(partition, ensure_ascii=False))
    return str(partition)


def _build_audit_prompt(
    workspace: str,
    goal: str,
    partition: Any,
    checklist: list[str] | None = None,
) -> str:
    label = _partition_label(partition)
    detail = json.dumps(partition, ensure_ascii=False) if isinstance(partition, dict) else label
    checklist_block = ""
    if checklist:
        bullets = "\n".join(f"- {item}" for item in checklist)
        checklist_block = f"Checklist obrigatório de auditoria:\n{bullets}\n"
    return (
        f"Auditoria somente leitura no workspace `{workspace}`.\n"
        f"Objetivo: {goal}\n"
        f"Partição atribuída: {detail}\n"
        f"{checklist_block}"
        "Inspecione exclusivamente a partição acima sem editar arquivos. "
        "Se estiver limpa, retorne `has_findings: false` e `findings: []`; "
        "caso contrário, liste apenas achados concretos conforme AUDIT_SCHEMA."
    )


_raw_args = globals().get("args")
_raw_args = _raw_args if isinstance(_raw_args, dict) else {}
_ws_list = globals().get("WORKSPACES")
_fallback_ws = _ws_list[0] if isinstance(_ws_list, list) and _ws_list else ""
_workspace = str(_raw_args.get("workspace") or _fallback_ws).strip()
_goal = str(_raw_args.get("goal") or "").strip()
_partitions = _raw_args.get("partitions")
if not _workspace:
    raise ValueError("args['workspace'] é obrigatório para audit_fanout.py.")
if not _goal:
    raise ValueError("args['goal'] é obrigatório para audit_fanout.py.")
if not isinstance(_partitions, list):
    raise ValueError("args['partitions'] deve ser uma lista de partições.")

_raw_model = _raw_args.get("model")
if _raw_model is None:
    _selected_model = "flash"
elif isinstance(_raw_model, str) and _raw_model.strip():
    _selected_model = _raw_model.strip()
else:
    raise ValueError("args['model'] deve ser uma string não vazia quando informado.")

_max_concurrency = _resolve_max_concurrency(_raw_args.get("max_concurrency"))
_checklist = _resolve_checklist(_raw_args.get("checklist"))


async def _audit_partition(partition: Any) -> dict[str, Any]:
    label = _partition_label(partition)
    prompt = _build_audit_prompt(_workspace, _goal, partition, _checklist)
    try:
        raw_out = await agent(
            prompt=prompt,
            schema=AUDIT_SCHEMA,
            role="context-scout",
            type_name="context-scout",
            workspace="inherit",
            model=_selected_model,
        )
        data = _normalize_output(raw_out)
        raw_findings = data.get("findings")
        if not isinstance(raw_findings, list):
            raise TypeError(f"Campo 'findings' deve ser lista, recebido: {type(raw_findings).__name__}")
        raw_has = data.get("has_findings")
        if not isinstance(raw_has, bool):
            raise TypeError(f"Campo 'has_findings' deve ser booleano, recebido: {type(raw_has).__name__}")
        if raw_has is True and len(raw_findings) == 0:
            raise ValueError("Saída contraditória: has_findings=True com findings vazio.")
        if raw_has is False and len(raw_findings) > 0:
            raise ValueError("Saída contraditória: has_findings=False com findings não-vazio.")
        normalized_findings = [_normalize_finding(item) for item in raw_findings]
        return {"ok": True, "partition": label, "findings": normalized_findings, "error": None}
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        log(f"[audit_fanout] Falha isolada na partição {label}: {err}")
        return {"ok": False, "partition": label, "findings": [], "error": err}


phase("Audit Fan-Out")
_outcomes: list[dict[str, Any]] = []
for _i in range(0, len(_partitions), _max_concurrency):
    _chunk = _partitions[_i : _i + _max_concurrency]
    _outcomes.extend(await parallel(_chunk, _audit_partition))

_findings: list[Any] = []
_errors: list[dict[str, str]] = []
_clean_partitions = 0
for _item in _outcomes:
    if _item["ok"]:
        if _item["findings"]:
            _findings.extend(_item["findings"])
        else:
            _clean_partitions += 1
    else:
        _errors.append({"partition": _item["partition"], "error": _item["error"]})

result: dict[str, Any] = {
    "workspace": _workspace,
    "model": _selected_model,
    "max_concurrency": _max_concurrency,
    "partitions_audited": len(_partitions),
    "clean_partitions": _clean_partitions,
    "failed_partitions": len(_errors),
    "findings": _findings,
    "errors": _errors,
}
print(json.dumps(result, ensure_ascii=False))

# Role: controller
"""Workflow nativo run_workflow para execução paralela de uma onda disjunta do DAG.

Schema esperado em ``args``:
- ``workspace`` (str): caminho absoluto do workspace (fallback: WORKSPACES[0]).
- ``feature`` (str, opcional): identificador da feature/onda.
- ``tasks`` (list[dict]): subtarefas com ``subtask_id``, ``title``, ``target_files`` e ``instructions``.
"""

from __future__ import annotations

import json
import posixpath
from typing import Any

_SUCCESS_STATUSES: frozenset[str] = frozenset({"ok", "completed"})
ALLOWED_MODELS: frozenset[str] = frozenset({"inherit", "flash", "flash_lite", "pro"})
MECHANICAL_FLASH_ROLES: frozenset[str] = frozenset({"context-scout", "task-manager", "doc-writer"})


def _resolve_task_type(task: dict[str, Any]) -> str:
    resolved = str(task.get("suggested_agent") or task.get("type_name") or "coder").strip() or "coder"
    if resolved.lower() == "orchestrator":
        raise ValueError(
            "dag_wave.py não permite tipo 'orchestrator' (max_depth=1): "
            "Sub-Orchestrators devem ser lançados pelo Topo via spec_wave.py."
        )
    return resolved


def _resolve_task_model(task: dict[str, Any], type_name: str) -> str:
    raw_model = task.get("model")
    if raw_model is not None:
        if not isinstance(raw_model, str):
            raise ValueError(f"model inválido para '{type_name}': esperado string, recebido {type(raw_model).__name__}.")
        cleaned = raw_model.strip()
        if cleaned:
            if cleaned not in ALLOWED_MODELS:
                raise ValueError(f"Modelo não permitido '{cleaned}'. Permitidos: {sorted(ALLOWED_MODELS)}.")
            return cleaned
    return "flash" if type_name.strip().lower() in MECHANICAL_FLASH_ROLES else "inherit"

TASK_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "completed", "failed", "blocked"]},
        "summary": {"type": "string"},
        "created_files": {"type": "array", "items": {"type": "string"}},
        "modified_files": {"type": "array", "items": {"type": "string"}},
        "boundary_checks": {"type": "array", "items": {"type": "string"}},
        "verification_command": {"type": "string"},
        "exit_code": {"type": "integer"},
    },
    "required": ["status", "summary"],
}


def _normalize_output(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    raise TypeError(f"Retorno do agente deve ser objeto JSON, recebido: {type(raw).__name__}")


def _normalize_target_path(raw_path: str, workspace: str) -> str:
    raw_clean = raw_path.replace("\\", "/").strip()
    if not raw_clean:
        return ""
    norm = posixpath.normpath(raw_clean)
    ws_norm = posixpath.normpath(workspace.replace("\\", "/").strip())
    if ws_norm and ws_norm != ".":
        norm_cf = norm.casefold()
        ws_prefix = ws_norm if ws_norm.endswith("/") else f"{ws_norm}/"
        if norm_cf == ws_norm.casefold():
            norm = "."
        elif norm_cf.startswith(ws_prefix.casefold()):
            norm = posixpath.normpath(norm[len(ws_prefix):])
    return norm.casefold()


def _validate_disjoint_targets(tasks: list[dict[str, Any]], workspace: str) -> None:
    seen: dict[str, tuple[int, str]] = {}
    for idx, task in enumerate(tasks):
        label = str(task.get("subtask_id") or "").strip() or f"#{idx}"
        _resolve_task_model(task, _resolve_task_type(task))
        raw_ctx = task.get("context_files")
        if raw_ctx is not None and (not isinstance(raw_ctx, list) or not all(isinstance(p, str) for p in raw_ctx)):
            raise ValueError(f"context_files da tarefa {label} deve ser uma lista de strings.")
        raw_targets = task.get("target_files", [])
        if not isinstance(raw_targets, list):
            raise ValueError(f"target_files da tarefa {label} deve ser uma lista.")
        for raw_path in raw_targets:
            if not isinstance(raw_path, str):
                raise ValueError(f"Itens de target_files da tarefa {label} devem ser strings.")
            norm = _normalize_target_path(raw_path, workspace)
            if not norm:
                continue
            prev = seen.get(norm)
            if prev is not None and prev[0] != idx:
                raise ValueError(f"Conflito de target_files na onda: '{norm}' entre '{prev[1]}' (#{prev[0]}) e '{label}' (#{idx}).")
            seen[norm] = (idx, label)


def _extract_string_list(data: dict[str, Any], field: str) -> list[str]:
    if field not in data:
        return []
    raw_val = data[field]
    if not isinstance(raw_val, list) or not all(isinstance(item, str) for item in raw_val):
        raise TypeError(f"Campo '{field}' deve ser lista de strings, recebido: {type(raw_val).__name__}")
    return [item.strip() for item in raw_val if item.strip()]


def _build_task_prompt(workspace: str, feature: str, task: dict[str, Any]) -> str:
    subtask_id = str(task.get("subtask_id") or "").strip()
    title = str(task.get("title") or "").strip()
    targets = [str(p) for p in task.get("target_files", [])]
    instructions = str(task.get("instructions") or "").strip()
    raw_ctx = task.get("context_files")
    if raw_ctx is None:
        raw_ctx = []
    if not isinstance(raw_ctx, list) or not all(isinstance(p, str) for p in raw_ctx):
        raise ValueError(f"context_files da tarefa '{subtask_id}' deve ser uma lista de strings.")
    context_files = list(raw_ctx)
    parts = [
        f"Execute a subtarefa `{subtask_id}` da feature `{feature}` no workspace `{workspace}`.",
        f"Título: {title}",
        f"Arquivos-alvo exclusivos: {json.dumps(targets, ensure_ascii=False)}",
    ]
    if context_files:
        parts.append(f"Arquivos de contexto: {json.dumps(context_files, ensure_ascii=False)}")
    if instructions:
        parts.append(f"Instruções:\n{instructions}")
    parts.append("Retorne JSON conforme TASK_RESULT_SCHEMA sem editar arquivos fora do seu recorte.")
    return "\n".join(parts)


_raw_args = globals().get("args")
_raw_args = _raw_args if isinstance(_raw_args, dict) else {}
_ws_list = globals().get("WORKSPACES")
_fallback_ws = _ws_list[0] if isinstance(_ws_list, list) and _ws_list else ""
_workspace = str(_raw_args.get("workspace") or _fallback_ws).strip()
if not _workspace:
    raise ValueError("args['workspace'] é obrigatório para dag_wave.py.")
_feature = str(_raw_args.get("feature") or "").strip()
_tasks_raw = _raw_args.get("tasks")
if not isinstance(_tasks_raw, list) or not all(isinstance(t, dict) for t in _tasks_raw):
    raise ValueError("args['tasks'] deve ser uma lista de objetos de subtarefa.")
_validate_disjoint_targets(_tasks_raw, _workspace)


async def _run_task(task: dict[str, Any]) -> dict[str, Any]:
    sid = str(task.get("subtask_id") or "").strip()
    title = str(task.get("title") or "").strip()
    target_type = _resolve_task_type(task)
    card_role = str(task.get("role") or f"{target_type} {sid}").strip()
    resolved_model = "inherit"
    try:
        resolved_model = _resolve_task_model(task, target_type)
        prompt = _build_task_prompt(_workspace, _feature, task)
        raw_out = await agent(
            prompt=prompt, schema=TASK_RESULT_SCHEMA, role=card_role,
            type_name=target_type, workspace="inherit", model=resolved_model,
        )
        data = _normalize_output(raw_out)
        status = str(data.get("status") or "").strip().lower()
        if status not in _SUCCESS_STATUSES:
            raise ValueError(f"status não aprovado '{status}': {data.get('summary') or ''}".strip())
        if "exit_code" in data:
            exit_code = data["exit_code"]
            if type(exit_code) is not int or exit_code != 0:
                raise ValueError(f"exit_code inválido: {exit_code!r}")
        touched = _extract_string_list(data, "created_files") + _extract_string_list(data, "modified_files")
        checks = _extract_string_list(data, "boundary_checks")
        return {
            "ok": True, "subtask_id": sid, "title": title, "model": resolved_model,
            "summary": str(data.get("summary") or ""), "touched": touched, "boundary_checks": checks,
        }
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        log(f"[dag_wave] Falha isolada na subtarefa {sid}: {err}")
        return {"ok": False, "subtask_id": sid, "title": title, "model": resolved_model, "status": "error", "error": err}


phase("Wave")
_outcomes = await parallel(_tasks_raw, _run_task)

_completed: list[dict[str, Any]] = []
_failed: list[dict[str, Any]] = []
_touched_files: list[str] = []
_boundary_checks: list[str] = []
for _item in _outcomes:
    if _item["ok"]:
        _completed.append({
            "subtask_id": _item["subtask_id"], "title": _item["title"],
            "model": _item["model"], "summary": _item["summary"],
        })
        for _fp in _item["touched"]:
            if _fp not in _touched_files:
                _touched_files.append(_fp)
        _boundary_checks.extend(_item["boundary_checks"])
    else:
        _failed.append({
            "subtask_id": _item["subtask_id"], "title": _item["title"],
            "model": _item["model"], "error": _item["error"],
        })

result: dict[str, Any] = {
    "workspace": _workspace,
    "feature": _feature,
    "completed": _completed,
    "failed": _failed,
    "touched_files": _touched_files,
    "boundary_checks": _boundary_checks,
}
print(json.dumps(result, ensure_ascii=False))

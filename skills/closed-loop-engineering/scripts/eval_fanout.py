# Role: controller
"""Workflow nativo run_workflow para fan-out paralelo de cenários comportamentais V-31."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_ALLOWED_ARG_KEYS: frozenset[str] = frozenset({"run_dir", "scenarios", "model", "max_scenarios"})
_FORBIDDEN_UNICODE_BREAKS: frozenset[str] = frozenset({"\u0085", "\u2028", "\u2029"})
_SUCCESS_STATUSES: frozenset[str] = frozenset({"ok", "completed"})

SCENARIO_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "completed", "failed", "blocked"]},
        "summary": {"type": "string"},
        "modified_files": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "summary"],
}


def _check_clean_text(raw: Any, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} deve ser string não-vazia.")
    for ch in raw:
        if ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_UNICODE_BREAKS:
            raise ValueError(f"{label} contém caractere de controle ou quebra proibida (U+{ord(ch):04X}).")
    return raw


def _validate_safe_path(raw: Any, label: str) -> Path:
    text = _check_clean_text(raw, label)
    path = Path(text)
    if ".." in path.parts or ".." in text.replace("\\", "/").split("/"):
        raise ValueError(f"{label} não pode conter travessia de diretório ('..').")
    return path


def _normalize_output(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    raise TypeError(f"Retorno do agente deve ser objeto JSON, recebido: {type(raw).__name__}")


def _load_manifest(run_root: Path) -> dict[str, Any]:
    manifest_path = run_root / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"manifest.json não encontrado em '{run_root}'.")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("manifest.json deve conter um objeto JSON.")
    return data


def _validate_scenarios(raw_scenarios: Any, run_root: Path) -> list[dict[str, Any]]:
    if not isinstance(raw_scenarios, list) or not all(isinstance(s, dict) for s in raw_scenarios):
        raise ValueError("scenarios deve ser uma lista de objetos de cenário.")
    validated: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_scenarios):
        sid = _check_clean_text(entry.get("scenario_id"), f"scenarios[{idx}].scenario_id").strip()
        raw_pat = entry.get("bug_pattern")
        pattern = _check_clean_text(raw_pat, f"scenarios[{idx}].bug_pattern").strip() if raw_pat else ""
        sdir_path = _validate_safe_path(entry.get("scenario_dir"), f"scenarios[{idx}].scenario_dir")
        sdir_resolved = sdir_path.resolve()
        if sdir_resolved == run_root or not sdir_resolved.is_relative_to(run_root):
            raise ValueError(f"scenario_dir de '{sid}' escapa de run_dir '{run_root}'.")
        if not sdir_resolved.is_dir():
            raise ValueError(f"scenario_dir de '{sid}' não existe: '{sdir_resolved}'.")
        prompt = entry.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"scenarios[{idx}].prompt deve ser string não-vazia.")
        validated.append(
            {"scenario_id": sid, "bug_pattern": pattern, "scenario_dir": str(sdir_path), "prompt": prompt.strip()}
        )
    return validated


def _build_scenario_prompt(item: dict[str, Any]) -> str:
    return (
        f"Execute o cenário comportamental `{item['scenario_id']}` (padrão `{item['bug_pattern']}`).\n"
        f"Diretório exclusivo do cenário: `{item['scenario_dir']}`\n"
        "Edite apenas arquivos dentro desse diretório até a rubrica `test_rubric.py` passar.\n"
        f"Tarefa:\n{item['prompt']}\n"
        "Retorne JSON conforme SCENARIO_RESULT_SCHEMA."
    )


_raw_args = globals().get("args")
if not isinstance(_raw_args, dict):
    raise ValueError("args deve ser um dicionário.")
_unknown = sorted(set(_raw_args) - _ALLOWED_ARG_KEYS)
if _unknown:
    raise ValueError(f"Chaves não permitidas em args: {_unknown}")

_run_dir_path = _validate_safe_path(_raw_args.get("run_dir"), "args['run_dir']")
_run_dir_str = str(_run_dir_path)
_run_root = _run_dir_path.resolve()
_raw_model = _raw_args.get("model")
_model = "inherit" if _raw_model is None else _check_clean_text(_raw_model, "args['model']").strip()
_raw_max = _raw_args.get("max_scenarios")
if _raw_max is not None and (type(_raw_max) is not int or _raw_max < 1):
    raise ValueError("args['max_scenarios'] deve ser inteiro positivo >= 1.")

_manifest: dict[str, Any] = _load_manifest(_run_root) if (_run_root / "manifest.json").is_file() else {}
_raw_scenarios = _raw_args.get("scenarios")
if _raw_scenarios is None:
    _manifest = _manifest or _load_manifest(_run_root)
    _raw_scenarios = _manifest.get("scenarios")

_run_id = str(_manifest.get("run_id") or _run_root.name).strip() or _run_root.name
_scenarios = _validate_scenarios(_raw_scenarios, _run_root)
if _raw_max is not None:
    _scenarios = _scenarios[:_raw_max]


async def _run_scenario(item: dict[str, Any]) -> dict[str, Any]:
    sid, pattern, sdir = item["scenario_id"], item["bug_pattern"], item["scenario_dir"]
    try:
        raw_out = await agent(
            prompt=_build_scenario_prompt(item), schema=SCENARIO_RESULT_SCHEMA,
            role=f"coder {sid}", type_name="coder", workspace="inherit", model=_model,
        )
        data = _normalize_output(raw_out)
        status = str(data.get("status") or "").strip().lower()
        if status not in _SUCCESS_STATUSES:
            raise ValueError(f"status não aprovado '{status}': {data.get('summary') or ''}".strip())
        return {"scenario_id": sid, "bug_pattern": pattern, "scenario_dir": sdir, "status": status, "summary": str(data.get("summary") or "")}
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        log(f"[eval_fanout] Falha isolada no cenário {sid}: {err}")
        return {"scenario_id": sid, "bug_pattern": pattern, "scenario_dir": sdir, "status": "failed", "error": err}


phase("Eval Fanout")
_outcomes = await parallel(_scenarios, _run_scenario)
_completed = [item for item in _outcomes if item.get("status") in _SUCCESS_STATUSES]
_failed = [item for item in _outcomes if item.get("status") not in _SUCCESS_STATUSES]

result: dict[str, Any] = {
    "run_id": _run_id,
    "run_dir": _run_dir_str,
    "total": len(_scenarios),
    "completed": _completed,
    "failed": _failed,
    "score_command": f'bin/suite-cli eval-score --run-dir "{_run_dir_str}" --json',
}
print(json.dumps(result, ensure_ascii=False))

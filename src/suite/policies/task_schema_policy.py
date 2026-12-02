# Role: policy
"""Política pura de validação e normalização do Schema v2 de subtarefas."""

import posixpath
import re
from typing import Any

_LINES_PATTERN = re.compile(r"^([1-9]\d*)(?:-([1-9]\d*))?$")
_WINDOWS_DRIVE_PATTERN = re.compile(r"^[A-Za-z]:")


def _normalize_relative_posix_path(raw_path: Any) -> tuple[str | None, str | None]:
    if not isinstance(raw_path, str):
        return None, "campo 'path' deve ser string não vazia."
    stripped = raw_path.strip()
    if not stripped:
        return None, "campo 'path' não pode ser vazio."
    if stripped.startswith(("/", "\\")) or _WINDOWS_DRIVE_PATTERN.match(stripped):
        return None, f"caminho absoluto não permitido em 'path': {raw_path!r}."

    posix_raw = stripped.replace("\\", "/")
    raw_segments = [seg for seg in posix_raw.split("/") if seg]
    if any(seg == ".." for seg in raw_segments):
        return None, f"segmento '..' não permitido em 'path': {raw_path!r}."

    normalized = posixpath.normpath(posix_raw)
    if normalized in {".", ".."} or normalized.startswith(("/", "../")):
        return None, f"caminho inválido após normalização em 'path': {raw_path!r}."
    return normalized, None


def _validate_lines_spec(raw_lines: Any) -> tuple[str | None, str | None]:
    if not isinstance(raw_lines, str):
        return None, "campo 'lines' deve ser string no formato 'N' ou 'A-B'."
    cleaned = raw_lines.strip()
    match = _LINES_PATTERN.match(cleaned)
    if not match:
        return None, f"formato inválido em 'lines': {raw_lines!r} (esperado 'N' ou 'A-B' com inteiros positivos)."
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) is not None else start
    if start < 1 or end < start:
        return None, f"intervalo inválido em 'lines': {raw_lines!r} (exigido 1 <= A <= B)."
    return cleaned, None


def validate_context_entry(
    entry: Any,
    field_name: str,
    index: int,
) -> tuple[dict[str, str] | None, str | None]:
    """Valida e normaliza uma entrada estruturada de context_files ou reference_files."""
    prefix = f"{field_name}[{index}]"
    if not isinstance(entry, dict):
        return None, f"{prefix}: entrada deve ser objeto com chaves 'path', 'lines' e 'reason'."

    norm_path, path_err = _normalize_relative_posix_path(entry.get("path"))
    if path_err is not None or norm_path is None:
        return None, f"{prefix}: {path_err}"

    norm_lines, lines_err = _validate_lines_spec(entry.get("lines"))
    if lines_err is not None or norm_lines is None:
        return None, f"{prefix}: {lines_err}"

    raw_reason = entry.get("reason")
    if not isinstance(raw_reason, str) or not raw_reason.strip():
        return None, f"{prefix}: campo 'reason' deve ser string não vazia."

    return {
        "path": norm_path,
        "lines": norm_lines,
        "reason": raw_reason.strip(),
    }, None


def _validate_context_list(
    raw_value: Any,
    field_name: str,
    errors: list[str],
) -> list[dict[str, str]]:
    if raw_value is None:
        return []
    if not isinstance(raw_value, list):
        errors.append(f"campo '{field_name}' deve ser uma lista de objetos {{path, lines, reason}}.")
        return []
    normalized_items: list[dict[str, str]] = []
    for idx, item in enumerate(raw_value):
        norm_item, err = validate_context_entry(item, field_name, idx)
        if err is not None or norm_item is None:
            errors.append(err or f"{field_name}[{idx}]: entrada inválida.")
        else:
            normalized_items.append(norm_item)
    return normalized_items


def validate_subtask_schema_v2(subtask: dict[str, Any]) -> dict[str, Any]:
    """Valida uma subtarefa no Schema v2 preservando os demais campos originais."""
    if not isinstance(subtask, dict):
        return {
            "ok": False,
            "errors": ["subtarefa deve ser um objeto JSON."],
            "normalized": {},
        }

    errors: list[str] = []
    normalized = dict(subtask)

    raw_suggested = subtask.get("suggested_agent")
    if not isinstance(raw_suggested, str) or not raw_suggested.strip():
        errors.append("campo obrigatório 'suggested_agent' deve ser string não vazia.")
    else:
        normalized["suggested_agent"] = raw_suggested.strip()

    if "agent_id" not in subtask or subtask.get("agent_id") is None:
        normalized["agent_id"] = None
    else:
        raw_agent_id = subtask.get("agent_id")
        if not isinstance(raw_agent_id, str) or not raw_agent_id.strip():
            errors.append("campo opcional 'agent_id' deve ser None ou string não vazia.")
        else:
            normalized["agent_id"] = raw_agent_id.strip()

    normalized["context_files"] = _validate_context_list(subtask.get("context_files"), "context_files", errors)
    normalized["reference_files"] = _validate_context_list(subtask.get("reference_files"), "reference_files", errors)

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "normalized": normalized,
    }


def validate_subtasks_schema_v2(subtasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Valida todas as subtarefas de uma feature e agrega erros estruturados por ID."""
    schema_errors: list[dict[str, Any]] = []
    normalized_subtasks: list[dict[str, Any]] = []

    for idx, subtask in enumerate(subtasks, start=1):
        sub_id = str(subtask.get("id", f"{idx:02d}")).strip() if isinstance(subtask, dict) else f"{idx:02d}"
        result = validate_subtask_schema_v2(subtask)
        if not result["ok"]:
            schema_errors.append({"id": sub_id, "errors": result["errors"]})
        normalized_subtasks.append(result["normalized"])

    return {
        "ok": len(schema_errors) == 0,
        "schema_errors": schema_errors,
        "normalized_subtasks": normalized_subtasks,
    }

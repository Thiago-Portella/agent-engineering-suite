# Role: policy
"""Política pura de validação, ciclo de vida imutável e retenção de session bundles (.tmp/sessions/)."""

import math
import posixpath
import re
from typing import Any

SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
VALID_SESSION_MODES = frozenset({"light", "full"})
VALID_CLOSE_STATUSES = frozenset({"completed", "aborted"})
CLOSED_SESSION_STATUSES = frozenset({"completed", "aborted", "closed"})
SECONDS_PER_DAY = 86400.0


def validate_session_id(session_id: str) -> str:
    """Valida session_id rejeitando vazio, path traversal, separadores e caracteres inseguros."""
    cleaned = str(session_id).strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not SAFE_SESSION_ID_RE.match(cleaned)
    ):
        raise ValueError(f"Identificador de sessão inválido: {session_id!r}")
    return cleaned


def validate_artifact_path(artifact: str) -> str:
    """Valida e normaliza caminho POSIX relativo de artefato, bloqueando traversal e caminhos absolutos."""
    cleaned = str(artifact).strip()
    if not cleaned:
        raise ValueError("Caminho de artefato não pode ser vazio.")
    if cleaned.startswith("/") or cleaned.startswith("\\") or WINDOWS_DRIVE_RE.match(cleaned):
        raise ValueError(f"Caminho absoluto não permitido para artefato: {artifact!r}")

    posix_raw = cleaned.replace("\\", "/")
    segments = [seg for seg in posix_raw.split("/") if seg]
    if ".." in segments:
        raise ValueError(f"Path traversal ('..') não permitido para artefato: {artifact!r}")

    normalized = posixpath.normpath(posix_raw)
    if normalized in {"", ".", ".."} or normalized.startswith("/") or normalized.startswith("../"):
        raise ValueError(f"Caminho normalizado inválido para artefato: {artifact!r}")
    return normalized


def build_session_manifest(
    session_id: str,
    goal: str,
    now_iso: str,
    mode: str = "light",
) -> dict[str, Any]:
    """Constrói o manifesto inicial canônico de um session bundle."""
    safe_id = validate_session_id(session_id)
    cleaned_mode = str(mode).strip().lower()
    if cleaned_mode not in VALID_SESSION_MODES:
        raise ValueError(
            f"Modo de sessão inválido: {mode!r}. Valores aceitos: {sorted(VALID_SESSION_MODES)}."
        )
    ts = str(now_iso)
    goal_text = str(goal)
    return {
        "session_id": safe_id,
        "goal": goal_text,
        "mode": cleaned_mode,
        "status": "active",
        "phase": "init",
        "created_at": ts,
        "updated_at": ts,
        "files": [],
        "subagents": [],
        "events": [{"at": ts, "type": "init", "phase": "init", "note": goal_text}],
        "summary": "",
    }


def apply_session_update(
    manifest: dict[str, Any],
    now_iso: str,
    phase: str | None = None,
    files: list[str] | None = None,
    note: str | None = None,
    subagents: list[str] | None = None,
) -> dict[str, Any]:
    """Atualiza fase, arquivos, subagentes deduplicados e eventos sem mutar o manifesto original."""
    current_status = str(manifest.get("status", "")).strip().lower()
    if current_status in CLOSED_SESSION_STATUSES:
        raise ValueError("Sessão já encerrada não pode ser atualizada.")

    updated: dict[str, Any] = dict(manifest)
    current_files = list(manifest.get("files", []))
    current_subagents = list(manifest.get("subagents", []))
    events = [dict(item) if isinstance(item, dict) else item for item in manifest.get("events", [])]

    if files is not None:
        for raw_file in files:
            safe_file = validate_artifact_path(raw_file)
            if safe_file not in current_files:
                current_files.append(safe_file)

    if subagents is not None:
        for raw_sub in subagents:
            clean_sub = str(raw_sub).strip()
            if clean_sub and clean_sub not in current_subagents:
                current_subagents.append(clean_sub)

    effective_phase = str(manifest.get("phase", "init"))
    if phase is not None and str(phase).strip():
        effective_phase = str(phase).strip()
        updated["phase"] = effective_phase

    ts = str(now_iso)
    event_entry: dict[str, Any] = {"at": ts, "type": "update", "phase": effective_phase}
    if note is not None and str(note).strip():
        event_entry["note"] = str(note).strip()
    events.append(event_entry)

    updated["files"] = current_files
    updated["subagents"] = current_subagents
    updated["events"] = events
    updated["updated_at"] = ts
    return updated


def close_session_manifest(
    manifest: dict[str, Any],
    now_iso: str,
    status: str = "completed",
    summary: str = "",
) -> dict[str, Any]:
    """Transiciona manifesto ativo para estado encerrado sem mutar o dicionário original."""
    current_status = str(manifest.get("status", "")).strip().lower()
    if current_status in CLOSED_SESSION_STATUSES:
        raise ValueError("Sessão já encerrada.")

    cleaned_status = str(status).strip().lower()
    if cleaned_status not in VALID_CLOSE_STATUSES:
        raise ValueError(
            f"Status de encerramento inválido: {status!r}. Valores aceitos: {sorted(VALID_CLOSE_STATUSES)}."
        )

    updated: dict[str, Any] = dict(manifest)
    updated["files"] = list(manifest.get("files", []))
    events = [dict(item) if isinstance(item, dict) else item for item in manifest.get("events", [])]
    ts = str(now_iso)
    summary_text = str(summary)
    events.append({"at": ts, "type": "close", "status": cleaned_status, "note": summary_text})

    updated["status"] = cleaned_status
    updated["summary"] = summary_text
    updated["closed_at"] = ts
    updated["updated_at"] = ts
    updated["events"] = events
    return updated


def plan_session_cleanup(
    entries: list[dict[str, Any]],
    now_ts: float,
    session_days: int = 7,
) -> dict[str, Any]:
    """Planeja limpeza de .tmp/sessions/* protegendo sessões ativas e timestamps inválidos."""
    limit_seconds = max(0, int(session_days)) * SECONDS_PER_DAY
    remove: list[dict[str, Any]] = []
    keep: list[dict[str, Any]] = []

    try:
        now_val = float(now_ts)
    except (TypeError, ValueError):
        now_val = float("nan")
    now_is_finite = math.isfinite(now_val)

    for entry in entries:
        status = str(entry.get("status", "active")).strip().lower()
        if status not in CLOSED_SESSION_STATUSES:
            keep.append({**entry, "reason": "active_or_protected"})
            continue

        try:
            mtime = float(entry.get("mtime", now_val))
        except (TypeError, ValueError):
            mtime = float("nan")
        if not now_is_finite or not math.isfinite(mtime):
            keep.append({**entry, "reason": "invalid_timestamp_preserved"})
            continue

        age_seconds = max(0.0, now_val - mtime)
        if age_seconds > limit_seconds:
            remove.append({**entry, "reason": f"expired_closed_gt_{max(0, int(session_days))}d"})
        else:
            keep.append({**entry, "reason": "within_retention_window"})

    return {"remove": remove, "keep": keep}

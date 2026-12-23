# Role: adapter
"""Adaptador seguro de leitura limitada em logs do runtime Antigravity (anti-traversal e anti-symlink)."""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Sequence
from pathlib import Path

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.policies.antigravity_runtime_binding_policy import (
    extract_brain_dir_and_conv_from_transcript_path,
    is_bindable_subagent_role,
    is_safe_session_id,
    parse_parent_transcript_invoke_bindings,
    parse_workflow_task_log_for_child,
)

MAX_CANDIDATE_PARENTS = 6
MAX_TASK_LOGS_TO_SCAN = 8
MAX_TASK_LOG_HEAD_BYTES = 65536
MAX_TRANSCRIPT_TAIL_BYTES = 262144
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_LOGGER = logging.getLogger(__name__)

def _log_diag(message: str) -> None:
    try:
        append_diagnostic_log("runtime_binding", message)
    except OSError as exc:
        _LOGGER.debug("Falha ao gravar diagnóstico runtime_binding: %s", exc)

def _stat_is_reparse(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT) != 0

def _has_link_or_junction(path: Path) -> bool:
    is_junc = getattr(path, "is_junction", None)
    return path.is_symlink() or (callable(is_junc) and bool(is_junc()))

def _is_link_or_reparse(path: Path) -> bool:
    """Retorna True se o caminho for symlink, junction/reparse point ou inacessível (fail-closed)."""
    try:
        return _has_link_or_junction(path) or _stat_is_reparse(os.lstat(path))
    except FileNotFoundError as exc:
        _LOGGER.debug("Caminho ausente ao verificar link/reparse '%s': %s", path.name, exc)
        return True
    except (OSError, ValueError) as exc:
        _log_diag(f"Falha ao inspecionar link/reparse em '{path.name}': {exc}")
        return True

def _safe_child_dir(parent: Path, name: str) -> Path | None:
    """Resolve um subdiretório filho imediato bloqueando traversal, symlinks e junctions."""
    if not isinstance(name, str) or not name or name != name.strip() or any(ch in name for ch in "/\\\x00:") or name in {".", ".."}:
        return None
    cand = parent / name
    if _is_link_or_reparse(cand):
        return None
    try:
        if not cand.is_dir():
            return None
        cand_res, parent_res = cand.resolve(), parent.resolve()
        return cand if cand_res != parent_res and cand_res.is_relative_to(parent_res) else None
    except (OSError, ValueError) as exc:
        _log_diag(f"Falha ao validar subdiretório '{name}': {exc}")
        return None

def _safe_read_bounded(file_path: Path, parent_dir: Path, *, max_bytes: int, from_tail: bool) -> str:
    """Lê no máximo max_bytes (head ou tail) de um arquivo regular contido em parent_dir."""
    if max_bytes <= 0 or _is_link_or_reparse(file_path):
        return ""
    try:
        if not file_path.is_file():
            return ""
        file_res, parent_res = file_path.resolve(), parent_dir.resolve()
        if file_res == parent_res or not file_res.is_relative_to(parent_res):
            return ""
        with file_res.open("rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return ""
            if from_tail:
                fh.seek(0, os.SEEK_END)
                start = max(0, fh.tell() - max_bytes)
                if start > 0:
                    fh.seek(start - 1)
                    raw_data = fh.read(max_bytes + 1)
                    body = raw_data[1:]
                    data = body if raw_data[:1] == b"\n" else (body[nl + 1 :] if (nl := body.find(b"\n")) >= 0 else b"")
                else:
                    fh.seek(0)
                    data = fh.read(max_bytes)
            else:
                data = fh.read(max_bytes)
        return data.decode("utf-8", errors="replace")
    except FileNotFoundError as exc:
        _LOGGER.debug("Arquivo ausente na leitura limitada '%s': %s", file_path.name, exc)
        return ""
    except (OSError, ValueError) as exc:
        _log_diag(f"Falha na leitura limitada de '{file_path.name}': {exc}")
        return ""

def _validate_brain_dir_from_transcript_path(transcript_path: str, expected_conv_id: str) -> Path | None:
    """Valida transcriptPath contra expected_conv_id e garante brain_dir seguro no disco."""
    if not is_safe_session_id(expected_conv_id):
        return None
    if (extracted := extract_brain_dir_and_conv_from_transcript_path(transcript_path)) is None:
        return None
    brain_dir_str, path_conv_id = extracted
    if path_conv_id.lower() != expected_conv_id.strip().lower():
        return None
    brain_dir = Path(brain_dir_str)
    if _is_link_or_reparse(brain_dir):
        return None
    try:
        if not brain_dir.is_dir():
            return None
        brain_res = brain_dir.resolve()
    except (OSError, ValueError) as exc:
        _log_diag(f"Falha ao validar brain_dir '{brain_dir.name}': {exc}")
        return None
    conv_dir = brain_dir / path_conv_id
    try:
        st = os.lstat(conv_dir)
        invalid_conv = _stat_is_reparse(st) or _has_link_or_junction(conv_dir) or not stat.S_ISDIR(st.st_mode)
        conv_res = None if invalid_conv else conv_dir.resolve()
    except FileNotFoundError as exc:
        _LOGGER.debug("Diretório de conversa '%s' ainda não criado: %s", path_conv_id, exc)
        return brain_dir
    except (OSError, ValueError) as exc:
        _log_diag(f"Falha ao inspecionar diretório '{path_conv_id}': {exc}")
        return None
    return brain_dir if conv_res is not None and conv_res != brain_res and conv_res.is_relative_to(brain_res) else None

def _scan_parent_task_logs(tasks_dir: Path, child_conv_id: str) -> str:
    candidates: list[tuple[int, str, Path]] = []
    try:
        with os.scandir(tasks_dir) as it:
            for entry in it:
                name = entry.name
                if not (name.startswith("task-") and name.endswith(".log")):
                    continue
                entry_path = tasks_dir / name
                if _is_link_or_reparse(entry_path):
                    continue
                try:
                    st = os.lstat(entry_path)
                except OSError as exc:
                    _LOGGER.debug("Falha lstat em '%s': %s", name, exc)
                    continue
                if stat.S_ISREG(st.st_mode):
                    candidates.append((st.st_mtime_ns, name, entry_path))
    except OSError as exc:
        _log_diag(f"Falha ao listar tasks em '{tasks_dir.name}': {exc}")
        return ""
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _, _, log_path in candidates[:MAX_TASK_LOGS_TO_SCAN]:
        if text := _safe_read_bounded(log_path, tasks_dir, max_bytes=MAX_TASK_LOG_HEAD_BYTES, from_tail=False):
            role = parse_workflow_task_log_for_child(text, child_conv_id, allow_sub_orchestrator=True)
            if is_bindable_subagent_role(role, allow_sub_orchestrator=True):
                return role
    return ""

def _read_sysgen_transcript_tail(sysgen: Path) -> str:
    logs_dir = _safe_child_dir(sysgen, "logs")
    return _safe_read_bounded(logs_dir / "transcript.jsonl", logs_dir, max_bytes=MAX_TRANSCRIPT_TAIL_BYTES, from_tail=True) if logs_dir is not None else ""

def resolve_child_role_from_parent_logs(
    transcript_path: str, child_conv_id: str, candidate_parent_ids: Sequence[str]
) -> tuple[str, str] | None:
    """Resolve (parent_id, role) de child_conv_id inspecionando task-*.log e transcript.jsonl dos pais."""
    if not is_safe_session_id(child_conv_id) or isinstance(candidate_parent_ids, (str, bytes)):
        return None
    clean_child = child_conv_id.strip()
    child_lower = clean_child.lower()
    if (brain_dir := _validate_brain_dir_from_transcript_path(transcript_path, clean_child)) is None:
        return None
    seen_parents: set[str] = set()
    for raw_parent in candidate_parent_ids:
        if len(seen_parents) >= MAX_CANDIDATE_PARENTS:
            break
        if not is_safe_session_id(raw_parent):
            continue
        clean_parent = raw_parent.strip()
        parent_lower = clean_parent.lower()
        if parent_lower == child_lower or parent_lower in seen_parents:
            continue
        seen_parents.add(parent_lower)
        p_dir = _safe_child_dir(brain_dir, clean_parent)
        sysgen = _safe_child_dir(p_dir, ".system_generated") if p_dir is not None else None
        if sysgen is None:
            continue
        if (tasks_dir := _safe_child_dir(sysgen, "tasks")) is not None:
            role = _scan_parent_task_logs(tasks_dir, clean_child)
            if is_bindable_subagent_role(role, allow_sub_orchestrator=True):
                return clean_parent, role
        if text := _read_sysgen_transcript_tail(sysgen):
            for cid, role in parse_parent_transcript_invoke_bindings(text, allow_sub_orchestrator=True).items():
                if cid.lower() == child_lower and is_bindable_subagent_role(role, allow_sub_orchestrator=True):
                    return clean_parent, role
    return None

def resolve_post_tool_invoke_bindings_from_transcript(
    transcript_path: str, parent_conv_id: str, *, step_idx: int | None = None
) -> list[tuple[str, str]]:
    """Extrai vínculos ordenados (child_conv_id, role) do tail de transcript.jsonl do pai."""
    if not is_safe_session_id(parent_conv_id):
        return []
    clean_parent = parent_conv_id.strip()
    if (brain_dir := _validate_brain_dir_from_transcript_path(transcript_path, clean_parent)) is None:
        return []
    p_dir = _safe_child_dir(brain_dir, clean_parent)
    sysgen = _safe_child_dir(p_dir, ".system_generated") if p_dir is not None else None
    if sysgen is None or not (text := _read_sysgen_transcript_tail(sysgen)):
        return []
    parent_lower = clean_parent.lower()
    bindings = parse_parent_transcript_invoke_bindings(text, target_step_idx=step_idx, allow_sub_orchestrator=True)
    return sorted(
        (cid, role)
        for cid, role in bindings.items()
        if cid.lower() != parent_lower and is_bindable_subagent_role(role, allow_sub_orchestrator=True)
    )

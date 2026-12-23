# Role: policy
"""Regras puras de sanitização de refs de checkpoint, especificação de worktree e retenção."""

import math
import re
from typing import Any, Iterable

CHECKPOINT_REF_PREFIX = "refs/suite-checkpoints/"
AUTO_SESSION_LABEL = "auto-session"
DEFAULT_MAX_AUTO_CHECKPOINTS = 20
_RAW_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_FULL_REF_RE = re.compile(r"^refs/suite-checkpoints/([A-Za-z0-9_-]{1,48})/([A-Za-z0-9_-]{1,48})$")
_REPO_HASH_RE = re.compile(r"^[0-9a-f]{8,64}$")
_WORKTREE_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_SECONDS_PER_DAY = 86400.0


def validate_worktree_branch_name(branch_name: str) -> str:
    """Valida nome de branch Git seguro para worktree (ex.: feat/<spec_id>) sem traversal ou metacaracteres."""
    if not isinstance(branch_name, str) or not _WORKTREE_BRANCH_RE.fullmatch(branch_name) or branch_name.upper() == "HEAD":
        raise ValueError("Nome de branch inválido para worktree.")
    if ".." in branch_name or "//" in branch_name or branch_name.startswith(("/", "-", ".")) or branch_name.endswith(("/", ".")):
        raise ValueError("Nome de branch inseguro para worktree.")
    if any(not seg or seg.startswith(".") or seg.endswith((".", ".lock")) for seg in branch_name.split("/")):
        raise ValueError("Segmento de branch inseguro para worktree.")
    return branch_name


def sanitize_checkpoint_segment(raw: str) -> str:
    """Valida e trunca um segmento seguro de ref/worktree para [A-Za-z0-9_-]{1,48}."""
    if not isinstance(raw, str) or not _RAW_SEGMENT_RE.fullmatch(raw):
        raise ValueError("Segmento de checkpoint inválido.")
    return raw[:48]


def build_checkpoint_ref(session_id: str, label: str) -> str:
    """Monta uma referência Git isolada sob refs/suite-checkpoints/<sessao>/<label>."""
    safe_session = sanitize_checkpoint_segment(session_id)
    safe_label = sanitize_checkpoint_segment(label)
    return f"{CHECKPOINT_REF_PREFIX}{safe_session}/{safe_label}"


def parse_checkpoint_ref(ref_name: str) -> dict[str, str] | None:
    """Extrai session_id e label de uma ref sob refs/suite-checkpoints/, ou None se inválida."""
    if not isinstance(ref_name, str):
        return None
    match = _FULL_REF_RE.fullmatch(ref_name)
    if match is None:
        return None
    return {"session_id": match.group(1), "label": match.group(2)}


def build_worktree_spec(repo_hash: str, session_id: str, branch_name: str = "") -> dict[str, str]:
    """Constrói diretório relativo seguro e nome de branch para worktree gerenciado."""
    if not isinstance(repo_hash, str) or not _REPO_HASH_RE.fullmatch(repo_hash):
        raise ValueError("repo_hash inválido para especificação de worktree.")
    safe_session = sanitize_checkpoint_segment(session_id)
    if not isinstance(branch_name, str):
        raise ValueError("Nome de branch inválido para worktree.")
    resolved_branch = validate_worktree_branch_name(branch_name) if branch_name else f"suite/wt-{repo_hash}-{safe_session}"
    return {
        "repo_hash": repo_hash,
        "session_id": safe_session,
        "rel_dir": f"{repo_hash}/{safe_session}",
        "branch": resolved_branch,
    }


def _parse_valid_ts(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    ts = float(value)
    if not math.isfinite(ts) or math.copysign(1.0, ts) != 1.0:
        return None
    return ts


def plan_checkpoint_and_worktree_cleanup(
    refs: Iterable[dict[str, Any]],
    worktrees: Iterable[dict[str, Any]],
    *,
    active_session_ids: Iterable[str],
    now_ts: float,
    checkpoint_days: int = 7,
    worktree_days: int = 7,
) -> dict[str, list[dict[str, Any]]]:
    """Planeja expurgo determinístico de refs e worktrees expirados protegendo sessões ativas."""
    active_set = {str(sid) for sid in active_session_ids if str(sid)}
    now_val = _parse_valid_ts(now_ts)
    if now_val is None:
        return {"expired_refs": [], "expired_worktrees": [], "kept_active": []}

    cp_ttl = max(0, checkpoint_days) * _SECONDS_PER_DAY
    wt_ttl = max(0, worktree_days) * _SECONDS_PER_DAY
    expired_refs: list[dict[str, Any]] = []
    expired_worktrees: list[dict[str, Any]] = []
    kept_active: list[dict[str, Any]] = []

    for item in refs:
        sid = str(item.get("session_id") or "")
        if sid in active_set:
            kept_active.append(item)
            continue
        ts = _parse_valid_ts(item.get("created_ts"))
        if ts is not None and (now_val - ts) >= cp_ttl:
            expired_refs.append(item)

    for wt in worktrees:
        sid = str(wt.get("session_id") or "")
        if sid in active_set:
            kept_active.append(wt)
            continue
        mtime = _parse_valid_ts(wt.get("mtime"))
        if mtime is not None and (now_val - mtime) >= wt_ttl:
            expired_worktrees.append(wt)

    return {
        "expired_refs": expired_refs,
        "expired_worktrees": expired_worktrees,
        "kept_active": kept_active,
    }


def _auto_ref_sort_key(item: dict[str, Any]) -> tuple[float, str]:
    ts = _parse_valid_ts(item.get("created_ts"))
    return (ts if ts is not None else -1.0, str(item.get("ref") or ""))


def plan_auto_checkpoint_cap(
    refs: Iterable[dict[str, Any]],
    *,
    max_auto_refs: int = DEFAULT_MAX_AUTO_CHECKPOINTS,
    active_session_ids: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Planeja remoção das refs auto-session mais antigas acima do teto protegendo sessões ativas."""
    auto_refs = [item for item in refs if str(item.get("label") or "") == AUTO_SESSION_LABEL]
    cap = max(1, int(max_auto_refs))
    overflow = len(auto_refs) - cap
    if overflow < 1:
        return []
    active_set = {str(sid) for sid in active_session_ids if str(sid)}
    removable = [item for item in auto_refs if str(item.get("session_id") or "") not in active_set]
    removable.sort(key=_auto_ref_sort_key)
    return removable[:overflow]

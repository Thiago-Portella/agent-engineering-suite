# Role: policy
"""Política pura de normalização e contenção de caminhos absolutos em allowed_workspaces."""

from __future__ import annotations

import re
from collections.abc import Collection

WIN_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:[/\\]")
_SAFE_REL_WS_RE = re.compile(r"^(?:\.|[A-Za-z0-9._-]+(?:[/\\][A-Za-z0-9._-]+)*)$")
_UNSAFE_SCOPE_META_RE = re.compile(r"""[;|&<>(){}$`"'%*?!^@\x00-\x1f\x7f]""")


def has_path_traversal(raw: str) -> bool:
    """Retorna True se algum segmento do caminho for '..' (mesmo com espaços laterais)."""
    return isinstance(raw, str) and any(seg.strip() == ".." for seg in raw.replace("\\", "/").split("/"))


def is_abs_path_candidate(raw: str) -> bool:
    """Identifica se o token inicia como caminho absoluto POSIX, UNC ou com drive Windows."""
    if not isinstance(raw, str):
        return False
    lead = raw.lstrip()
    return lead.startswith(("/", "\\")) or bool(WIN_DRIVE_PREFIX_RE.match(lead))


def has_invalid_colon_or_ads(raw: str) -> bool:
    """Bloqueia ':' fora de prefixo de drive Windows válido (ex.: NTFS ADS 'a.txt:ads' ou 'C:rel')."""
    if not isinstance(raw, str) or ":" not in raw:
        return False
    return raw.count(":") != 1 or not bool(WIN_DRIVE_PREFIX_RE.match(raw))


def is_safe_rel_workspace(val: str) -> bool:
    """Valida caminho relativo seguro (sem '..' ou metacaracteres) para --workspace."""
    return isinstance(val, str) and bool(_SAFE_REL_WS_RE.fullmatch(val)) and not has_path_traversal(val)


def normalize_abs_workspace_path(raw: str) -> str:
    """Normaliza caminho absoluto (Windows case-insensitive, POSIX case-sensitive) ou retorna '' fail-closed."""
    if not isinstance(raw, str):
        return ""
    stripped = raw.strip()
    if not stripped or stripped.startswith("-") or _UNSAFE_SCOPE_META_RE.search(stripped) or has_invalid_colon_or_ads(stripped):
        return ""
    norm = stripped.replace("\\", "/")
    if norm.startswith("//"):
        return ""
    if WIN_DRIVE_PREFIX_RE.match(norm):
        canon = norm.lower()
    elif norm.startswith("/"):
        canon = norm
    else:
        return ""
    parts = [p for p in canon.split("/") if p]
    if not parts or (len(parts) == 1 and parts[0].endswith(":")) or any(p.strip() in {".", ".."} for p in parts):
        return ""
    return ("/" + "/".join(parts)) if canon.startswith("/") else "/".join(parts)


def is_path_within_allowed_workspaces(raw: str, allowed_workspaces: Collection[str]) -> bool:
    """Valida de forma pura se caminho absoluto está estritamente contido em allowed_workspaces."""
    if not isinstance(raw, str) or not raw or raw != raw.strip() or not allowed_workspaces:
        return False
    norm_val = normalize_abs_workspace_path(raw)
    if not norm_val:
        return False
    for aw in allowed_workspaces:
        if not isinstance(aw, str):
            continue
        norm_aw = normalize_abs_workspace_path(aw)
        if norm_aw and (norm_val == norm_aw or norm_val.startswith(norm_aw + "/")):
            return True
    return False


def is_safe_smoke_workspace(val: str, allowed_workspaces: Collection[str] = ()) -> bool:
    """Valida valor de --workspace em smoke-probe (relativo seguro ou absoluto contido)."""
    return is_safe_rel_workspace(val) or is_path_within_allowed_workspaces(val, allowed_workspaces)


def resolve_smoke_cmd_scope(ws_val: str, allowed_workspaces: tuple[str, ...]) -> tuple[str, ...]:
    """Deriva o escopo efetivo de caminhos absolutos para --cmd a partir de --workspace validado."""
    if not ws_val or ws_val == ".":
        return allowed_workspaces
    norm_abs = normalize_abs_workspace_path(ws_val)
    if norm_abs:
        return (norm_abs,)
    rel_parts = [p for p in ws_val.replace("\\", "/").split("/") if p and p != "."]
    if not rel_parts:
        return allowed_workspaces
    rel_suffix = "/".join(rel_parts)
    return tuple(f"{nw}/{rel_suffix}" for aw in allowed_workspaces if (nw := normalize_abs_workspace_path(aw)))

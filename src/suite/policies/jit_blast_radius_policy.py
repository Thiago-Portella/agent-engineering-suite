# Role: policy
"""Política pura de formatação compacta, dedup e sanitização de [BLAST-RADIUS-JIT] no PreToolUse."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

BLAST_RADIUS_JIT_HEADER_PREFIX = "[BLAST-RADIUS-JIT]"
DEFAULT_MAX_CODE_REFS = 8
DEFAULT_MAX_CONFIG_REFS = 4
DEFAULT_MAX_TOTAL_CHARS = 900

_DANGEROUS_TAG_RE = re.compile(r"\[(?:system|presence-mesh)\]", re.IGNORECASE)
_CONTROL_CATEGORIES = frozenset({"Cc", "Cf"})


def _clean_inline(text: Any) -> str:
    raw = "" if text is None else str(text)
    sanitized = "".join(
        " " if ch in "\r\n\t" else ("" if unicodedata.category(ch) in _CONTROL_CATEGORIES else ch)
        for ch in raw
    )
    sanitized = _DANGEROUS_TAG_RE.sub(lambda m: f"({m.group(0)[1:-1]})", sanitized)
    sanitized = sanitized.replace("<", "(").replace(">", ")")
    return " ".join(sanitized.split())


def _norm_rel(path: Any) -> str:
    if path is None:
        return ""
    cleaned = str(path).replace("\\", "/").strip()
    while cleaned.startswith("./") or cleaned.startswith("/"):
        cleaned = cleaned[2:] if cleaned.startswith("./") else cleaned[1:]
    cleaned = cleaned.rstrip("/")
    return "" if cleaned == "." else cleaned


def _safe_line(value: Any) -> int:
    if isinstance(value, bool):
        return 1
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return 1
    return max(1, parsed)


def _file_key(path: str, case_insensitive: bool) -> str:
    return path.casefold() if case_insensitive else path


def _truncate(text: str, limit: int) -> str:
    safe_limit = max(0, limit)
    if not safe_limit:
        return ""
    if len(text) <= safe_limit:
        return text
    if safe_limit <= 3:
        return text[:safe_limit]
    return text[: safe_limit - 3].rstrip() + "..."


def _collect_external_code_refs(
    raw_refs: Any,
    safe_path: str,
    *,
    case_insensitive: bool = False,
) -> list[tuple[str, int, str]]:
    if not isinstance(raw_refs, (list, tuple)):
        return []
    target_key = _file_key(safe_path, case_insensitive)
    unique: set[tuple[str, int, str]] = set()
    for item in raw_refs:
        if not isinstance(item, dict):
            continue
        file_norm = _norm_rel(item.get("file"))
        safe_file = _clean_inline(file_norm)
        if not safe_file or _file_key(safe_file, case_insensitive) == target_key:
            continue
        line = _safe_line(item.get("line"))
        symbol = _clean_inline(item.get("symbol"))
        unique.add((safe_file, line, symbol))
    return sorted(unique)


def _collect_external_config_refs(
    raw_refs: Any,
    safe_path: str,
    *,
    case_insensitive: bool = False,
) -> list[tuple[str, int]]:
    if not isinstance(raw_refs, (list, tuple)):
        return []
    target_key = _file_key(safe_path, case_insensitive)
    unique: set[tuple[str, int]] = set()
    for item in raw_refs:
        if not isinstance(item, dict):
            continue
        file_norm = _norm_rel(item.get("file"))
        safe_file = _clean_inline(file_norm)
        if not safe_file or _file_key(safe_file, case_insensitive) == target_key:
            continue
        line = _safe_line(item.get("line"))
        unique.add((safe_file, line))
    return sorted(unique)


def format_blast_radius_jit_block(
    rel_path: str,
    blast: dict[str, Any],
    *,
    max_code_refs: int = DEFAULT_MAX_CODE_REFS,
    max_config_refs: int = DEFAULT_MAX_CONFIG_REFS,
    max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
    case_insensitive: bool = False,
) -> str:
    """Formata bloco compacto [BLAST-RADIUS-JIT] com referências externas sanitizadas e truncamento seguro."""
    safe_path = _clean_inline(_norm_rel(rel_path))
    if max_total_chars < 1 or not safe_path or not isinstance(blast, dict):
        return ""

    code_limit = max(0, int(max_code_refs))
    config_limit = max(0, int(max_config_refs))
    if code_limit == 0 and config_limit == 0:
        return ""

    code_refs = _collect_external_code_refs(blast.get("code_references"), safe_path, case_insensitive=case_insensitive)
    config_refs = _collect_external_config_refs(blast.get("config_references"), safe_path, case_insensitive=case_insensitive)

    header = f"{BLAST_RADIUS_JIT_HEADER_PREFIX} (referencias externas de '{safe_path}'; dados informativos)"
    lines: list[str] = [header]

    if code_refs and code_limit > 0:
        shown_code = code_refs[:code_limit]
        rendered_code = [
            f"{cfile}:{cline} ({csym})" if csym else f"{cfile}:{cline}"
            for cfile, cline, csym in shown_code
        ]
        overflow = len(code_refs) - len(shown_code)
        suffix = f" (+{overflow} mais)" if overflow > 0 else ""
        lines.append(f"- callers ({len(code_refs)}): {', '.join(rendered_code)}{suffix}")

    if config_refs and config_limit > 0:
        shown_cfg = config_refs[:config_limit]
        rendered_cfg = [f"{cfile}:{cline}" for cfile, cline in shown_cfg]
        overflow = len(config_refs) - len(shown_cfg)
        suffix = f" (+{overflow} mais)" if overflow > 0 else ""
        lines.append(f"- configs ({len(config_refs)}): {', '.join(rendered_cfg)}{suffix}")

    if len(lines) == 1:
        return ""

    return _truncate("\n".join(lines), max_total_chars)

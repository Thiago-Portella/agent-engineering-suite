# Role: policy
"""Política pura de extração/validação de links relativos Markdown e orçamento de prompts."""

import posixpath
import re
from typing import Any

EXTERNAL_SCHEMES = ("http://", "https://", "mailto:", "file://", "tel:", "data:", "javascript:")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
MARKDOWN_LINK_RE = re.compile(r'(?<!!)\[([^\[\]\n]+)\]\(([^)\s\n]+)(?:\s+"[^"\n]*")?\)')


def _strip_inline_code(line: str) -> str:
    """Remove segmentos de código inline (`...`) via scanner linear O(n) estilo CommonMark."""
    if "`" not in line:
        return line
    out: list[str] = []
    n = len(line)
    i = 0
    while i < n:
        if line[i] != "`":
            out.append(line[i])
            i += 1
            continue
        start = i
        while i < n and line[i] == "`":
            i += 1
        delim_len = i - start
        # Procura delimitador de fechamento com exatamente o mesmo número de backticks
        j = i
        closed = False
        while j < n:
            if line[j] != "`":
                j += 1
                continue
            run_start = j
            while j < n and line[j] == "`":
                j += 1
            if (j - run_start) == delim_len:
                i = j
                closed = True
                break
        if not closed:
            out.append(line[start:i])
    return "".join(out)


def _is_external_or_anchor(target: str) -> bool:
    """Retorna True para URLs externas ou âncoras internas puras (#...)."""
    cleaned = target.strip()
    if not cleaned or cleaned.startswith("#"):
        return True
    lower = cleaned.lower()
    return any(lower.startswith(scheme) for scheme in EXTERNAL_SCHEMES)


def _normalize_posix(path_text: str) -> str:
    """Normaliza caminho POSIX relativo sem prefixo ./ nem barra final supérflua."""
    text = path_text.replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    normalized = posixpath.normpath(text)
    if normalized == ".":
        return ""
    return normalized.rstrip("/")


def extract_relative_markdown_links(markdown_text: str) -> list[dict[str, Any]]:
    """Extrai links Markdown relativos ignorando blocos cercados (``` / ~~~), inline code e URLs."""
    if not markdown_text:
        return []

    links: list[dict[str, Any]] = []
    active_fence_char: str | None = None
    active_fence_len = 0

    for line_no, raw_line in enumerate(markdown_text.splitlines(), start=1):
        fence_match = FENCE_RE.match(raw_line)
        if fence_match:
            token = fence_match.group(1)
            char = token[0]
            length = len(token)
            if active_fence_char is None:
                active_fence_char = char
                active_fence_len = length
                continue
            if char == active_fence_char and length >= active_fence_len and raw_line.strip() == char * len(raw_line.strip()):
                active_fence_char = None
                active_fence_len = 0
                continue

        if active_fence_char is not None:
            continue

        clean_line = _strip_inline_code(raw_line)
        for match in MARKDOWN_LINK_RE.finditer(clean_line):
            label = match.group(1).strip()
            target = match.group(2).strip().strip("<>")
            if _is_external_or_anchor(target):
                continue
            links.append({"line": line_no, "label": label, "target": target})

    return links


def _resolve_target_path(source_file: str, raw_target: str) -> str:
    """Resolve um destino relativo (removendo #fragmento e ?query) a partir do arquivo de origem."""
    target_no_frag = raw_target.split("#", 1)[0].split("?", 1)[0].strip()
    if not target_no_frag:
        return ""
    source_norm = _normalize_posix(source_file)
    base_dir = posixpath.dirname(source_norm)
    joined = posixpath.join(base_dir, target_no_frag) if base_dir else target_no_frag
    return _normalize_posix(joined)


def find_broken_markdown_links(
    doc_files_map: dict[str, str],
    existing_paths: set[str],
) -> list[dict[str, Any]]:
    """Valida todos os links relativos em doc_files_map contra o conjunto existing_paths normalizado."""
    normalized_existing = {_normalize_posix(p) for p in existing_paths if _normalize_posix(p)}
    broken: list[dict[str, Any]] = []

    for doc_path in sorted(doc_files_map.keys()):
        content = doc_files_map[doc_path]
        for item in extract_relative_markdown_links(content):
            resolved = _resolve_target_path(doc_path, item["target"])
            if not resolved or resolved.startswith("..") or resolved not in normalized_existing:
                broken.append(
                    {
                        "file": _normalize_posix(doc_path),
                        "line": item["line"],
                        "target": item["target"],
                        "resolved": resolved,
                    }
                )

    return broken


def _classify_prompt_category(prompt_path: str) -> str:
    """Determina a categoria de orçamento do prompt pelo primeiro segmento do caminho POSIX."""
    norm = _normalize_posix(prompt_path)
    if not norm:
        return "other"
    return norm.split("/", 1)[0].lower()


def _estimate_tokens(content: str) -> int:
    """Estimativa determinística de tokens (palavras + pontuação significativa, sem I/O)."""
    if not content:
        return 0
    return max(1, (len(content) + 3) // 4)


def audit_prompt_budget(
    prompt_files_map: dict[str, str],
    max_lines_map: dict[str, int],
    *,
    max_bytes_map: dict[str, int] | None = None,
    max_category_total_bytes_map: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Audita limites de linhas, bytes UTF-8 por arquivo/categoria e tokens estimados de prompts."""
    normalized_limits = {
        _normalize_posix(key): limit
        for key, limit in max_lines_map.items()
        if _normalize_posix(key)
    }
    normalized_byte_limits = (
        {
            norm: limit
            for key, limit in max_bytes_map.items()
            if (norm := _normalize_posix(key))
        }
        if max_bytes_map is not None
        else {}
    )
    files_report: dict[str, dict[str, Any]] = {}
    violations: list[str] = []
    category_bytes: dict[str, int] = {}
    total_lines = 0
    total_bytes = 0
    total_est_tokens = 0

    for raw_path in sorted(prompt_files_map.keys()):
        content = prompt_files_map[raw_path]
        norm_path = _normalize_posix(raw_path)
        line_count = len(content.splitlines())
        byte_count = len(content.encode("utf-8"))
        est_tokens = _estimate_tokens(content)
        category = _classify_prompt_category(norm_path)
        limit = normalized_limits.get(norm_path)
        if limit is None:
            limit = normalized_limits.get(category)
        byte_limit = normalized_byte_limits.get(norm_path)
        if byte_limit is None:
            byte_limit = normalized_byte_limits.get(category)

        total_lines += line_count
        total_bytes += byte_count
        total_est_tokens += est_tokens
        category_bytes[category] = category_bytes.get(category, 0) + byte_count
        files_report[norm_path] = {
            "category": category,
            "lines": line_count,
            "max_lines": limit,
            "bytes": byte_count,
            "max_bytes": byte_limit,
            "est_tokens": est_tokens,
        }

        if limit is not None and line_count > limit:
            violations.append(
                f"Prompt '{norm_path}' excede o orçamento de {category}: {line_count} linhas > máximo {limit}."
            )
        if byte_limit is not None and byte_count > byte_limit:
            violations.append(
                f"Prompt '{norm_path}' excede o orçamento de bytes de {category}: {byte_count} bytes > máximo {byte_limit}."
            )

    if max_category_total_bytes_map is not None:
        normalized_cat_limits = {
            norm.lower(): limit
            for key, limit in max_category_total_bytes_map.items()
            if (norm := _normalize_posix(key))
        }
        for cat, cat_limit in sorted(normalized_cat_limits.items()):
            cat_bytes = category_bytes.get(cat, 0)
            if cat_bytes > cat_limit:
                violations.append(
                    f"Categoria '{cat}' excede o orçamento total de bytes: {cat_bytes} bytes > máximo {cat_limit}."
                )

    return {
        "ok": len(violations) == 0,
        "total_lines": total_lines,
        "total_bytes": total_bytes,
        "total_est_tokens": total_est_tokens,
        "category_bytes": dict(sorted(category_bytes.items())),
        "files": files_report,
        "violations": violations,
    }

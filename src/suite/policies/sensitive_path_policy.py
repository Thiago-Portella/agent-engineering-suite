# Role: policy
"""Política pura de normalização e detecção de caminhos de produção sensíveis."""

from __future__ import annotations

import json
import re
from typing import Any

from suite.policies.change_impact_policy import is_critical_runtime_config
from suite.policies.code_hygiene_policy import CODE_EXTENSIONS
from suite.policies.path_identity_policy import extract_stem_and_suffix

DEFAULT_SENSITIVE_PATHS: tuple[str, ...] = (
    "hook",
    "hooks",
    "auth",
    "security",
    "db",
    "migrations",
    "payment",
    "billing",
    "crypto",
)

NON_PROD_DIR_PARTS: frozenset[str] = frozenset(
    {
        "tests",
        "test",
        "__tests__",
        "spec",
        "specs",
        "fixtures",
        "examples",
        "scratch",
        ".agents",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".tmp",
        "dist",
        "build",
        "target",
    }
)

_TEST_FILE_SUFFIXES: tuple[str, ...] = ("_test", ".test", ".spec", "tests")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_TOKEN_SPLIT_RE = re.compile(r"[_.-]+")


def _is_test_file_stem(stem_lower: str) -> bool:
    return any(
        (
            stem_lower == "conftest",
            stem_lower.startswith("test_"),
            stem_lower.endswith(_TEST_FILE_SUFFIXES),
        )
    )


def _is_eligible_sensitive_code_file(file_path: str) -> bool:
    """Retorna True se file_path é código de produção ou config crítico elegível (exclui testes e .agents)."""
    stem, suffix, parts = extract_stem_and_suffix(file_path)
    if not parts or (suffix not in CODE_EXTENSIONS and not is_critical_runtime_config(file_path)):
        return False
    dir_parts = {p.lower() for p in parts[:-1]}
    if dir_parts & NON_PROD_DIR_PARTS:
        return False
    return not _is_test_file_stem(stem.lower())


def _extract_path_tokens(segment: str) -> tuple[str, ...]:
    """Divide segmento em lowercase por fronteiras CamelCase/PascalCase e [_.-]+ preservando o segmento inteiro."""
    raw = segment.strip()
    if not raw:
        return ()
    camel_split = _CAMEL_BOUNDARY_RE.sub("_", raw).lower()
    subtokens = [tok for tok in _TOKEN_SPLIT_RE.split(camel_split) if tok]
    return tuple(dict.fromkeys([raw.lower(), *subtokens]))


def _normalize_single_pattern(entry: Any) -> str:
    if not isinstance(entry, str):
        raise ValueError(f"Item inválido em 'sensitive_paths': esperado string, recebido {type(entry).__name__}.")
    raw_text = entry.strip()
    if not raw_text:
        return ""
    if "\x00" in raw_text:
        raise ValueError("Caractere nulo proibido em 'sensitive_paths'.")
    raw_parts = raw_text.replace("\\", "/").split("/")
    if any(part == ".." for part in raw_parts):
        raise ValueError(f"Path traversal ('..') proibido em 'sensitive_paths': '{entry}'.")
    parts = [part.lower() for part in raw_parts if part not in {"", "."}]
    if not parts:
        raise ValueError(f"Caminho inválido em 'sensitive_paths': '{entry}'.")
    return "/".join(parts)


def normalize_sensitive_paths(raw: Any) -> list[str]:
    """Normaliza padrões sensíveis (lista, tupla, JSON array ou CSV) para lowercase POSIX sem duplicatas."""
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"JSON inválido em 'sensitive_paths': {exc.msg}") from exc
            if not isinstance(parsed, list):
                raise ValueError("'sensitive_paths' deve ser uma lista JSON de strings.")
            items: list[Any] = parsed
        else:
            items = text.split(",")
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise ValueError("Tipo inválido para 'sensitive_paths': esperado list, tuple ou str.")

    result: list[str] = []
    seen: set[str] = set()
    for entry in items:
        norm = _normalize_single_pattern(entry)
        if not norm:
            continue
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def is_sensitive_production_path(
    file_path: str,
    sensitive_paths: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """Retorna True se file_path for código de produção casando algum padrão sensível sem falso-positivo."""
    if not _is_eligible_sensitive_code_file(file_path):
        return False
    patterns = DEFAULT_SENSITIVE_PATHS if sensitive_paths is None else tuple(normalize_sensitive_paths(sensitive_paths))

    stem, _, parts = extract_stem_and_suffix(file_path)
    full_parts = tuple(p.lower() for p in parts)
    dir_parts = full_parts[:-1]
    stem_lower = stem.lower()
    bounded_stem = f"/{'/'.join(dir_parts + (stem_lower,))}/"
    bounded_full = f"/{'/'.join(full_parts)}/"

    match_tokens: set[str] = set()
    for raw_dir in parts[:-1]:
        match_tokens.update(_extract_path_tokens(raw_dir))
    match_tokens.update(_extract_path_tokens(stem))
    for dot_segment in stem.split("."):
        match_tokens.update(_extract_path_tokens(dot_segment))

    return any(
        (f"/{pat}/" in bounded_stem or f"/{pat}/" in bounded_full) if "/" in pat else (pat in match_tokens)
        for pat in patterns
    )

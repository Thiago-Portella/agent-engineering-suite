# Role: policy
"""Política pura de impacto de alterações, rastreio de configs/runtime, numstat e anti-downgrade de schema."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping

from suite.policies.code_hygiene_policy import CODE_EXTENSIONS
from suite.policies.path_identity_policy import extract_stem_and_suffix, is_test_module_path, normalize_posix_path

DIRTY_TRACKED_EXTENSIONS: frozenset[str] = CODE_EXTENSIONS | frozenset(
    {".json", ".yaml", ".yml", ".toml", ".sql", ".html", ".css", ".sh", ".ps1", ".cmd", ".bat"}
)
DIRTY_TRACKED_FILENAMES: frozenset[str] = frozenset(
    {"dockerfile", "makefile", "hooks.json", "plugin.json", "package.json", "pyproject.toml", "mcp_config.json"}
)
CRITICAL_RUNTIME_CONFIG_FILENAMES: frozenset[str] = frozenset(
    {"hooks.json", "plugin.json", "package.json", "pyproject.toml", "mcp_config.json"}
)
CRITICAL_RUNTIME_CONFIG_EXTENSIONS: frozenset[str] = frozenset({".sql"})
REVIEWABLE_ENTRYPOINT_NAMES: frozenset[str] = frozenset(
    {"index.ts", "index.tsx", "index.js", "index.jsx", "lib.rs", "mod.rs"}
)
SUBSTANTIAL_SINGLE_FILE_LINES: int = 30

_DIRTY_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".tmp",
        ".agents",
        "__pycache__",
        "node_modules",
        ".pytest_cache",
        ".hypothesis",
        ".venv",
        "venv",
        "build",
        "dist",
        "coverage",
        "lcov-report",
        ".wrangler",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".nyc_output",
        "target",
    }
)
_NON_RUNTIME_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".tmp",
        ".agents",
        "tests",
        "test",
        "__tests__",
        "node_modules",
        "scratch",
        "build",
        "dist",
        ".venv",
        "venv",
        "coverage",
        "lcov-report",
        ".wrangler",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".nyc_output",
        "target",
    }
)

_NUMSTAT_LINE_RE = re.compile(r"^(\d+)\t(\d+)\t(.+)$", re.ASCII)
_SQL_SCHEMA_VERSION_RE = re.compile(r"\bschema_version\s*=\s*(\d+)\b")
_SQL_USER_VERSION_RE = re.compile(r"\buser_version\s*=\s*(\d+)\b")


def _norm_rel_path(raw: str) -> str:
    norm = normalize_posix_path(raw)
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def relativize_to_workspace(file_path: str, workspace: str | None) -> str:
    """Normaliza barras e remove o prefixo do workspace por segmentos (case-insensitive)."""
    norm_file = _norm_rel_path(file_path)
    norm_ws = _norm_rel_path(workspace) if workspace else ""
    if not norm_ws:
        return norm_file
    fp_parts = norm_file.split("/")
    ws_parts = norm_ws.rstrip("/").split("/")
    n = len(ws_parts)
    rel_parts = fp_parts[n:]
    if rel_parts and [p.casefold() for p in fp_parts[:n]] == [p.casefold() for p in ws_parts]:
        return "/".join(rel_parts)
    return norm_file


def _extract_runtime_parts(file_path: str) -> tuple[str, str, set[str]]:
    """Extrai (basename_lower, suffix, parent_dirs_lower), retornando vazio para caminhos ignorados."""
    _, suffix, parts = extract_stem_and_suffix(file_path)
    dir_parts = {p.lower() for p in parts[:-1]}
    if not parts or (dir_parts & _NON_RUNTIME_DIRS):
        return "", "", set()
    return parts[-1].lower(), suffix, dir_parts


def _is_test_file_path(file_path: str) -> bool:
    return is_test_module_path(file_path, include_conftest=True)


def is_dirty_tracked_file(file_path: str) -> bool:
    """Retorna True se o caminho afeta código, runtime, config ou UI sujeitos a dirty_code."""
    _, suffix, parts = extract_stem_and_suffix(file_path)
    if not parts or ({p.lower() for p in parts[:-1]} & _DIRTY_IGNORED_DIRS):
        return False
    return parts[-1].lower() in DIRTY_TRACKED_FILENAMES or suffix in DIRTY_TRACKED_EXTENSIONS


def is_critical_runtime_config(file_path: str) -> bool:
    """Retorna True para configs críticos de runtime/hooks/empacotamento e migrações SQL."""
    name, suffix, _ = _extract_runtime_parts(file_path)
    return name in CRITICAL_RUNTIME_CONFIG_FILENAMES or suffix in CRITICAL_RUNTIME_CONFIG_EXTENSIONS


def is_reviewable_entrypoint_or_tool(file_path: str) -> bool:
    """Retorna True para entrypoints reais (index.ts, lib.rs, mod.rs) e scripts de código em tools/."""
    name, suffix, dir_parts = _extract_runtime_parts(file_path)
    return name in REVIEWABLE_ENTRYPOINT_NAMES or ("tools" in dir_parts and suffix in CODE_EXTENSIONS)


def parse_git_numstat_changed_lines(
    numstat_output: str,
    target_paths: Collection[str] | None = None,
) -> dict[str, int]:
    """Parseia saída de 'git diff --numstat' somando linhas adicionadas e removidas por arquivo."""
    allowed = (
        {_norm_rel_path(p).casefold() for p in target_paths if _norm_rel_path(p)}
        if target_paths is not None
        else None
    )
    totals: dict[str, int] = {}
    for raw_line in (numstat_output or "").splitlines():
        match = _NUMSTAT_LINE_RE.match(raw_line.strip())
        if not match:
            continue
        rel_path = _norm_rel_path(match.group(3))
        if not rel_path:
            continue
        if allowed is not None and rel_path.casefold() not in allowed:
            continue
        totals[rel_path] = totals.get(rel_path, 0) + int(match.group(1)) + int(match.group(2))
    return totals


def exceeds_substantial_change_threshold(
    changed_lines_by_file: Mapping[str, int],
    *,
    threshold: int = SUBSTANTIAL_SINGLE_FILE_LINES,
) -> bool:
    """Retorna True se algum arquivo não-teste rastreado atingir ou exceder o limiar de linhas."""
    return any(
        lines >= threshold and is_dirty_tracked_file(path) and not _is_test_file_path(path)
        for path, lines in changed_lines_by_file.items()
    )


def parse_project_sql_versions(sql_header_text: str) -> tuple[int | None, int | None]:
    """Extrai (schema_version, user_version) dos comentários iniciais de .agents/project.sql."""
    header_lines: list[str] = []
    for raw_line in (sql_header_text or "").splitlines()[:5]:
        stripped = raw_line.lstrip("\ufeff \t")
        if not stripped:
            continue
        if not stripped.startswith("--"):
            break
        header_lines.append(stripped)
    head = "\n".join(header_lines)
    schema_match = _SQL_SCHEMA_VERSION_RE.search(head)
    user_match = _SQL_USER_VERSION_RE.search(head)
    return (
        int(schema_match.group(1)) if schema_match else None,
        int(user_match.group(1)) if user_match else None,
    )


def is_schema_downgrade_risk(
    *,
    db_user_version: int | None = None,
    sql_user_version: int | None = None,
    expected_user_version: int,
) -> bool:
    """Retorna True se project.db ou project.sql declarar user_version superior à suportada."""
    db_newer = db_user_version is not None and db_user_version > expected_user_version
    sql_newer = sql_user_version is not None and sql_user_version > expected_user_version
    return db_newer or sql_newer

# Role: adapter
"""Adaptador determinístico de normalização de raízes e varredura de módulos em disco."""

from __future__ import annotations

import json
import logging
import re
from contextlib import closing
from pathlib import Path
from typing import Any

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.policies.code_hygiene_policy import (
    CODE_EXTENSIONS,
    IGNORED_GENERATED_DIR_PARTS,
    ROLE_PATTERN,
    is_js_ts_tooling_or_declaration_file,
    is_test_code_file,
)
from suite.policies.project_sql_policy import VALID_MODULE_ROLES

_LOGGER = logging.getLogger(__name__)

_SKIP_DIRS = (
    frozenset({
        ".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache",
        ".hypothesis", ".tmp", "dist", "build", "target", "bin", "obj",
    })
    | IGNORED_GENERATED_DIR_PARTS
)
_DEFAULT_TEST_DIRS = frozenset({"tests", "test", "__tests__"})
_UNC_PREFIX_RE = re.compile(r"^[\\/]{2}")
_DRIVE_OR_COLON_RE = re.compile(r":")
_INFER_DIR_ROLES = {
    "policies": "policy", "adapters": "adapter", "services": "service",
    "controllers": "controller", "entities": "entity", "values": "value", "ports": "port",
}
_INFER_ROLE_EXTS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx"})
_INFER_ROLE_SUFFIXES = ("policy", "adapter", "service", "controller", "value", "entity", "port")
_ROOT_DEFAULT_DIRS = ("src", "tools")


def _read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="latin-1")


def _is_safe_file(path: Path, root: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return path.resolve().is_relative_to(root)
    except OSError as exc:
        _LOGGER.debug("Falha ao resolver caminho '%s': %s", path, exc)
        return False


def _validate_single_root(item: Any, field_name: str) -> str:
    if not isinstance(item, str):
        raise ValueError(f"Item inválido em '{field_name}': esperado string, recebido {type(item).__name__}.")
    raw_text = item.strip()
    if not raw_text:
        raise ValueError(f"Caminho vazio não é permitido em '{field_name}'.")
    if "\x00" in raw_text:
        raise ValueError(f"Caractere nulo proibido em '{field_name}'.")
    if _UNC_PREFIX_RE.match(raw_text):
        raise ValueError(f"Caminho UNC absoluto proibido em '{field_name}': '{item}'.")
    if _DRIVE_OR_COLON_RE.search(raw_text):
        raise ValueError(f"Drive ou ':' proibido em '{field_name}': '{item}'.")

    posix = raw_text.replace("\\", "/")
    if posix.startswith("/"):
        raise ValueError(f"Caminho absoluto proibido em '{field_name}': '{item}'.")

    raw_parts = posix.split("/")
    if any(part == ".." for part in raw_parts):
        raise ValueError(f"Path traversal ('..') proibido em '{field_name}': '{item}'.")

    while posix.startswith("./"):
        posix = posix[2:]
    posix = posix.rstrip("/")

    cleaned_parts = [part for part in posix.split("/") if part and part != "."]
    if not cleaned_parts:
        raise ValueError(f"Caminho vazio após normalização em '{field_name}': '{item}'.")
    return "/".join(cleaned_parts)


def normalize_project_roots(raw: Any, field_name: str = "source_roots") -> list[str]:
    """Normaliza e valida raízes relativas POSIX removendo duplicatas e bloqueando path traversal."""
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
                raise ValueError(f"JSON inválido em '{field_name}': {exc.msg}") from exc
            if not isinstance(parsed, list):
                raise ValueError(f"'{field_name}' deve ser uma lista JSON de caminhos.")
            items: list[Any] = parsed
        else:
            items = [part.strip() for part in text.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise ValueError(f"Tipo inválido para '{field_name}': esperado list, tuple ou str.")

    result: list[str] = []
    seen: set[str] = set()
    for entry in items:
        norm = _validate_single_root(entry, field_name)
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def _load_configured_roots(root: Path) -> tuple[list[str] | None, list[str] | None]:
    if not ProjectDbCoreAdapter.has_project_store(root):
        return None, None
    try:
        with closing(ProjectDbCoreAdapter.connect_ro(root)) as conn:
            rows = conn.execute(
                "SELECT key, value FROM project_meta WHERE key IN ('source_roots', 'test_roots');"
            ).fetchall()
    except Exception as exc:
        _LOGGER.debug("Não foi possível ler source_roots/test_roots de '%s': %s", root, exc)
        return None, None

    meta = {str(r["key"]): str(r["value"]) for r in rows}
    src_roots = normalize_project_roots(meta["source_roots"], "source_roots") if "source_roots" in meta else None
    tst_roots = normalize_project_roots(meta["test_roots"], "test_roots") if "test_roots" in meta else None
    return src_roots, tst_roots


def _extract_role(lines: list[str], rel_path: str) -> str:
    for line in lines[:10]:
        match = ROLE_PATTERN.match(line)
        if match:
            role = match.group(1).lower()
            if role in VALID_MODULE_ROLES:
                return role
    if Path(rel_path).suffix.lower() in _INFER_ROLE_EXTS:
        parts = rel_path.lower().split("/")
        for part in parts[:-1]:
            if part in _INFER_DIR_ROLES:
                return _INFER_DIR_ROLES[part]
        stem = Path(rel_path).stem.lower()
        for suffix in _INFER_ROLE_SUFFIXES:
            if stem.endswith((f"_{suffix}", f"-{suffix}", f".{suffix}")):
                return suffix
    return "service"


def _is_under_any_prefix(rel_posix: str, prefixes: list[str]) -> bool:
    for pref in prefixes:
        if rel_posix == pref or rel_posix.startswith(f"{pref}/"):
            return True
    return False


def _is_excluded_as_test(
    rel_posix: str,
    test_roots: list[str] | None,
    *,
    is_explicit_file: bool = False,
) -> bool:
    if test_roots and _is_under_any_prefix(rel_posix, test_roots):
        return True
    if is_explicit_file:
        return False
    return is_test_code_file(rel_posix)


def _has_skipped_dir(rel_parts: tuple[str, ...]) -> bool:
    return any(part.lower() in _SKIP_DIRS for part in rel_parts[:-1])


def _iter_safe_subdirs(parent: Path) -> list[Path]:
    try:
        entries = sorted(parent.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        _LOGGER.debug("Falha ao listar diretório '%s': %s", parent, exc)
        return []
    result: list[Path] = []
    for entry in entries:
        name = entry.name
        if name.startswith(".") or name.lower() in _SKIP_DIRS or name.lower() in _DEFAULT_TEST_DIRS:
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        result.append(entry)
    return result


def _discover_default_source_roots(root: Path) -> list[str]:
    """Descobre ['src', 'tools'] e subprojetos */src e */*/src seguros quando source_roots não está configurado."""
    roots: list[str] = list(_ROOT_DEFAULT_DIRS)
    for lvl1 in _iter_safe_subdirs(root):
        if lvl1.name in _ROOT_DEFAULT_DIRS:
            continue
        lvl1_src = lvl1 / "src"
        if lvl1_src.is_dir() and not lvl1_src.is_symlink():
            roots.append(f"{lvl1.name}/src")
        for lvl2 in _iter_safe_subdirs(lvl1):
            if lvl2.name == "src":
                continue
            lvl2_src = lvl2 / "src"
            if lvl2_src.is_dir() and not lvl2_src.is_symlink():
                roots.append(f"{lvl1.name}/{lvl2.name}/src")
    return roots


def _collect_from_root_entry(
    ws_root: Path,
    entry_rel: str,
    *,
    allowed_exts: frozenset[str],
    test_roots: list[str] | None,
    found: dict[str, Path],
) -> None:
    target = ws_root / entry_rel
    if target.is_symlink() or not target.exists():
        return
    try:
        if not target.resolve().is_relative_to(ws_root):
            return
    except OSError as exc:
        _LOGGER.debug("Falha ao validar alvo '%s': %s", target, exc)
        return

    is_explicit_file = target.is_file()
    candidates = [target] if is_explicit_file else target.rglob("*")
    for item in candidates:
        if item.suffix.lower() not in allowed_exts or not _is_safe_file(item, ws_root):
            continue
        rel = item.relative_to(ws_root)
        if _has_skipped_dir(rel.parts):
            continue
        rel_posix = rel.as_posix()
        if is_js_ts_tooling_or_declaration_file(rel_posix):
            continue
        if _is_excluded_as_test(rel_posix, test_roots, is_explicit_file=is_explicit_file):
            continue
        found[rel_posix] = item


def scan_disk_modules(workspace: str | Path) -> list[dict[str, Any]]:
    """Varre módulos de produção do workspace respeitando source_roots/test_roots ou autodescoberta multi-stack."""
    root = Path(workspace).resolve()
    if not root.is_dir():
        return []

    source_roots, test_roots = _load_configured_roots(root)
    found: dict[str, Path] = {}
    entries_to_scan = source_roots if source_roots is not None else _discover_default_source_roots(root)

    for entry in entries_to_scan:
        _collect_from_root_entry(
            root, entry, allowed_exts=CODE_EXTENSIONS, test_roots=test_roots, found=found
        )

    modules: list[dict[str, Any]] = []
    for rel_posix in sorted(found):
        lines = _read_text_safe(found[rel_posix]).splitlines()
        modules.append(
            {
                "path": rel_posix,
                "role": _extract_role(lines, rel_posix),
                "line_count": len(lines),
            }
        )
    return modules

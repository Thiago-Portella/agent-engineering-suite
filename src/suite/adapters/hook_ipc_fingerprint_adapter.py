# Role: adapter
"""Cálculo rápido de fingerprint de código/schema para detectar daemons IPC defasados."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from suite.policies.project_schema_ddl import PROJECT_DB_USER_VERSION

_LOGGER = logging.getLogger(__name__)
_HEX_CHARS = frozenset("0123456789abcdef")


def _norm_root(raw_root: str) -> str:
    return os.path.normcase(os.path.normpath(raw_root))


def _scan_py_entries(dir_path: str, rel_prefix: str, entries: list[tuple[str, int, int]]) -> None:
    try:
        with os.scandir(dir_path) as it:
            scanned = sorted(it, key=lambda item: item.name)
    except OSError as exc:
        _LOGGER.debug("Diretório '%s' ignorado durante cálculo de fingerprint IPC: %s", dir_path, exc)
        return
    for entry in scanned:
        name = entry.name
        try:
            if entry.is_dir(follow_symlinks=False):
                if name == "__pycache__" or name.startswith("."):
                    continue
                sub_prefix = f"{rel_prefix}/{name}" if rel_prefix else name
                _scan_py_entries(entry.path, sub_prefix, entries)
                continue
            if not name.endswith(".py"):
                continue
            st = entry.stat()
        except OSError as exc:
            _LOGGER.debug("Entrada '%s' ignorada durante cálculo de fingerprint IPC: %s", name, exc)
            continue
        rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
        entries.append((rel_posix, st.st_size, st.st_mtime_ns))


def compute_suite_code_fingerprint(src_dir: Path | None = None) -> dict[str, Any]:
    """Calcula fingerprint SHA-256 determinístico dos módulos .py em src/suite + versão de schema."""
    root = (Path(src_dir) if src_dir is not None else Path(__file__).resolve().parents[2]).resolve()
    suite_dir = root / "suite"
    entries: list[tuple[str, int, int]] = []
    if suite_dir.is_dir():
        _scan_py_entries(str(suite_dir), "", entries)
    entries.sort(key=lambda item: item[0])
    hasher = hashlib.sha256()
    for rel_posix, size, mtime_ns in entries:
        hasher.update(f"{rel_posix}\0{size}\0{mtime_ns}\n".encode("utf-8"))
    return {
        "src_root": str(root),
        "schema_user_version": PROJECT_DB_USER_VERSION,
        "code_fingerprint": hasher.hexdigest(),
    }


def is_ipc_descriptor_fresh(
    descriptor: Mapping[str, Any],
    *,
    expected: Mapping[str, Any] | None = None,
) -> bool:
    """Valida se o descritor IPC corresponde à mesma árvore src/, versão de schema e código em disco."""
    if not isinstance(descriptor, Mapping):
        return False
    target = compute_suite_code_fingerprint() if expected is None else expected
    if not isinstance(target, Mapping):
        return False
    desc_root, exp_root = descriptor.get("src_root"), target.get("src_root")
    if not isinstance(desc_root, str) or not desc_root.strip():
        return False
    if not isinstance(exp_root, str) or not exp_root.strip():
        return False
    if _norm_root(desc_root) != _norm_root(exp_root):
        return False
    desc_ver, exp_ver = descriptor.get("schema_user_version"), target.get("schema_user_version")
    if type(desc_ver) is not int or type(exp_ver) is not int or desc_ver != exp_ver:
        return False
    desc_fp, exp_fp = descriptor.get("code_fingerprint"), target.get("code_fingerprint")
    if not isinstance(desc_fp, str) or not isinstance(exp_fp, str):
        return False
    if len(desc_fp) != 64 or len(exp_fp) != 64:
        return False
    if not all(ch in _HEX_CHARS for ch in desc_fp) or not all(ch in _HEX_CHARS for ch in exp_fp):
        return False
    return desc_fp == exp_fp

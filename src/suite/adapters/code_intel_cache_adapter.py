# Role: adapter
"""Adaptador de varredura segura e cache incremental de AST em $PLUGIN_DATA/code_intel_cache/."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from suite.adapters.code_intel_parser_adapter import is_code_file, is_config_file, parse_code_file
from suite.adapters.plugin_data_paths import append_diagnostic_log, atomic_write_json_text, code_intel_cache_dir

CACHE_SCHEMA_VERSION = 1
MAX_FILE_BYTES = 1_000_000
IGNORED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".tmp",
        "build",
        "dist",
        ".gradle",
        ".pytest_cache",
        ".hypothesis",
        ".mypy_cache",
        ".ruff_cache",
        "target",
    }
)


def workspace_exists(workspace: str) -> bool:
    """Verifica se o caminho informado existe e é um diretório legível."""
    if not workspace or not workspace.strip():
        return False
    return Path(workspace).expanduser().is_dir()


def _is_within_root(candidate: Path, root: Path) -> bool:
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        append_diagnostic_log("code_intel_cache", f"Symlink inválido ignorado ({candidate}): {exc}")
        return False
    cand_norm = os.path.normcase(str(resolved))
    root_norm = os.path.normcase(str(root)).rstrip("\\/")
    return cand_norm == root_norm or cand_norm.startswith(root_norm + os.sep)


def workspace_cache_path(workspace: str, data_dir: str | None = None) -> Path:
    """Resolve o caminho determinístico do cache JSON do workspace fora da árvore Git."""
    ws_root = Path(workspace).expanduser().resolve()
    digest = hashlib.sha256(os.path.normcase(str(ws_root)).encode("utf-8")).hexdigest()[:24]
    base_data = Path(data_dir).expanduser().resolve(strict=False) if data_dir else None
    return code_intel_cache_dir(base_data) / f"{digest}.json"


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def scan_workspace_files(workspace: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Varre o workspace ignorando diretórios de build/cache e symlinks/junctions fora do root."""
    ws_root = Path(workspace).expanduser().resolve()
    code_metas: list[dict[str, Any]] = []
    config_metas: list[dict[str, Any]] = []

    for dirpath, dirnames, filenames in os.walk(ws_root, followlinks=False):
        base = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in IGNORED_DIRS:
                continue
            dpath = base / dname
            if _is_link_or_junction(dpath) and not _is_within_root(dpath, ws_root):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = base / fname
            if _is_link_or_junction(fpath) and not _is_within_root(fpath, ws_root):
                continue
            rel = fpath.relative_to(ws_root).as_posix()
            is_code = is_code_file(rel)
            is_cfg = (not is_code) and is_config_file(rel)
            if not is_code and not is_cfg:
                continue
            try:
                st = fpath.stat()
            except OSError as exc:
                append_diagnostic_log("code_intel_cache", f"Falha stat em {rel}: {exc}")
                continue
            if st.st_size > MAX_FILE_BYTES:
                continue
            meta = {
                "path": rel,
                "abs_path": str(fpath),
                "mtime_ns": int(st.st_mtime_ns),
                "size": int(st.st_size),
            }
            if is_code:
                code_metas.append(meta)
            else:
                config_metas.append(meta)

    return code_metas, config_metas


def _load_cache_payload(cache_file: Path, data_dir: Path | None) -> tuple[bool, dict[str, Any]]:
    if not cache_file.is_file():
        return False, {}
    try:
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        append_diagnostic_log("code_intel_cache", f"Cache corrompido em {cache_file.name}: {exc}", data_dir=data_dir)
        return False, {}
    if not isinstance(payload, dict) or payload.get("schema_version") != CACHE_SCHEMA_VERSION:
        return False, {}
    files = payload.get("files")
    if not isinstance(files, dict):
        return False, {}
    return True, files


def load_or_update_index(workspace: str, data_dir: str | None = None) -> dict[str, Any]:
    """Atualiza incrementalmente o índice AST do workspace re-parseando apenas arquivos alterados."""
    base_data = Path(data_dir).expanduser().resolve(strict=False) if data_dir else None
    cache_file = workspace_cache_path(workspace, data_dir=data_dir)
    cache_existed, prev_files = _load_cache_payload(cache_file, data_dir=base_data)
    code_metas, config_metas = scan_workspace_files(workspace)

    next_files: dict[str, Any] = {}
    entries: list[dict[str, Any]] = []
    parsed_files = 0
    cached_files = 0

    for meta in code_metas:
        rel = meta["path"]
        prev = prev_files.get(rel)
        if (
            isinstance(prev, dict)
            and prev.get("mtime_ns") == meta["mtime_ns"]
            and prev.get("size") == meta["size"]
            and isinstance(prev.get("symbols"), list)
            and isinstance(prev.get("references"), list)
        ):
            next_files[rel] = prev
            entries.append(
                {
                    "path": rel,
                    "language": str(prev.get("language", "")),
                    "symbols": prev["symbols"],
                    "references": prev["references"],
                }
            )
            cached_files += 1
            continue

        try:
            content = Path(meta["abs_path"]).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            append_diagnostic_log("code_intel_cache", f"Falha leitura de {rel}: {exc}", data_dir=base_data)
            continue
        parsed = parse_code_file(rel, content)
        record = {
            "mtime_ns": meta["mtime_ns"],
            "size": meta["size"],
            "language": parsed["language"],
            "symbols": parsed["symbols"],
            "references": parsed["references"],
        }
        next_files[rel] = record
        entries.append(parsed)
        parsed_files += 1

    removed = set(prev_files.keys()) - set(next_files.keys())
    dirty = (not cache_existed) or parsed_files > 0 or bool(removed)
    if dirty:
        payload = {"schema_version": CACHE_SCHEMA_VERSION, "files": next_files}
        try:
            atomic_write_json_text(cache_file, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        except OSError as exc:
            append_diagnostic_log(
                "code_intel_cache",
                f"Falha ao gravar cache {cache_file.name}: {exc}",
                data_dir=base_data,
            )

    return {
        "entries": entries,
        "config_metas": config_metas,
        "parsed_files": parsed_files,
        "cached_files": cached_files,
        "cache_hit": not dirty,
        "cache_path": str(cache_file),
    }


def read_config_files(config_metas: list[dict[str, Any]], data_dir: str | None = None) -> list[dict[str, Any]]:
    """Lê arquivos de configuração (JSON/XML/YAML/TOML) para busca cross-boundary de blast_radius."""
    base_data = Path(data_dir).expanduser().resolve(strict=False) if data_dir else None
    loaded: list[dict[str, Any]] = []
    for meta in config_metas:
        rel = meta["path"]
        try:
            text = Path(meta["abs_path"]).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            append_diagnostic_log("code_intel_cache", f"Falha leitura config {rel}: {exc}", data_dir=base_data)
            continue
        loaded.append({"path": rel, "content": text})
    return loaded

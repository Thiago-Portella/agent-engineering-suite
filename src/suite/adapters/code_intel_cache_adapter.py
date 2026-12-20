# Role: adapter
"""Adaptador de varredura segura e cache incremental de AST em $PLUGIN_DATA/code_intel_cache/."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from suite.adapters.code_intel_parser_adapter import is_code_file, is_config_file, parse_code_file
from suite.adapters.plugin_data_paths import append_diagnostic_log, atomic_write_json_text, code_intel_cache_dir

CACHE_SCHEMA_VERSION = 1
MAX_FILE_BYTES = 1_000_000
_MAX_WARM_CONFIG_BYTES = 262_144
IGNORED_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".tmp", "build", "dist", ".gradle",
    ".pytest_cache", ".hypothesis", ".mypy_cache", ".ruff_cache", "target", "assets", "data",
    "packaging", ".cache", "vendor", "third_party", "coverage", "docs", "bin", "obj", ".next", ".agents",
})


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


def _scan_workspace_bounded(
    ws_root: Path, *, max_scan_files: int | None = None, deadline: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    code_metas: list[dict[str, Any]] = []
    config_metas: list[dict[str, Any]] = []
    scanned = 0

    for dirpath, dirnames, filenames in os.walk(ws_root, followlinks=False):
        if deadline is not None and time.monotonic() >= deadline:
            return None
        base = Path(dirpath)
        dirnames[:] = [
            dname for dname in sorted(dirnames)
            if dname not in IGNORED_DIRS
            and not (_is_link_or_junction(base / dname) and not _is_within_root(base / dname, ws_root))
        ]

        for fname in sorted(filenames):
            if deadline is not None and time.monotonic() >= deadline:
                return None
            is_code = is_code_file(fname)
            if not is_code and not is_config_file(fname):
                continue
            fpath = base / fname
            if _is_link_or_junction(fpath) and not _is_within_root(fpath, ws_root):
                continue
            if max_scan_files is not None:
                scanned += 1
                if scanned > max_scan_files:
                    return None
            rel = fpath.relative_to(ws_root).as_posix()
            try:
                st = fpath.stat()
            except OSError as exc:
                append_diagnostic_log("code_intel_cache", f"Falha stat em {rel}: {exc}")
                continue
            if st.st_size > MAX_FILE_BYTES:
                continue
            meta = {"path": rel, "abs_path": str(fpath), "mtime_ns": int(st.st_mtime_ns), "size": int(st.st_size)}
            (code_metas if is_code else config_metas).append(meta)

    return code_metas, config_metas


def scan_workspace_files(workspace: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Varre o workspace ignorando diretórios de build/cache e symlinks/junctions fora do root."""
    result = _scan_workspace_bounded(Path(workspace).expanduser().resolve())
    return result if result is not None else ([], [])


def _is_valid_cache_record(rec: Any) -> bool:
    return isinstance(rec, dict) and isinstance(rec.get("symbols"), list) and isinstance(rec.get("references"), list)


def _build_entry_from_record(rel: str, rec: dict[str, Any]) -> dict[str, Any]:
    return {"path": rel, "language": str(rec.get("language", "")), "symbols": rec["symbols"], "references": rec["references"]}


def _parse_and_record(rel: str, abs_path: Path, mtime_ns: int, size: int, data_dir: Path | None) -> tuple[dict[str, Any], dict[str, Any]] | None:
    try:
        content = abs_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        append_diagnostic_log("code_intel_cache", f"Falha leitura de {rel}: {exc}", data_dir=data_dir)
        return None
    parsed = parse_code_file(rel, content)
    record = {"mtime_ns": mtime_ns, "size": size, "language": parsed["language"], "symbols": parsed["symbols"], "references": parsed["references"]}
    return record, parsed


def _read_config_text(rel: str, abs_path: Path, data_dir: Path | None) -> dict[str, Any] | None:
    try:
        text = abs_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        append_diagnostic_log("code_intel_cache", f"Falha leitura config {rel}: {exc}", data_dir=data_dir)
        return None
    return {"path": rel, "content": text}


def _write_cache_payload(cache_file: Path, files: dict[str, Any], config_paths: list[str], data_dir: Path | None) -> None:
    payload = {"schema_version": CACHE_SCHEMA_VERSION, "files": files, "config_paths": config_paths}
    try:
        atomic_write_json_text(cache_file, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    except OSError as exc:
        append_diagnostic_log("code_intel_cache", f"Falha ao gravar cache {cache_file.name}: {exc}", data_dir=data_dir)


def _load_cache_payload(cache_file: Path, data_dir: Path | None) -> tuple[bool, dict[str, Any], list[str]]:
    if not cache_file.is_file():
        return False, {}, []
    try:
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        append_diagnostic_log("code_intel_cache", f"Cache corrompido em {cache_file.name}: {exc}", data_dir=data_dir)
        return False, {}, []
    if not isinstance(payload, dict) or payload.get("schema_version") != CACHE_SCHEMA_VERSION or not isinstance(payload.get("files"), dict):
        return False, {}, []
    raw_cfg = payload.get("config_paths")
    config_paths = [p for p in raw_cfg if isinstance(p, str)] if isinstance(raw_cfg, list) else []
    return True, payload["files"], config_paths


def load_or_update_index(workspace: str, data_dir: str | None = None) -> dict[str, Any]:
    """Atualiza incrementalmente o índice AST do workspace re-parseando apenas arquivos alterados."""
    base_data = Path(data_dir).expanduser().resolve(strict=False) if data_dir else None
    cache_file = workspace_cache_path(workspace, data_dir=data_dir)
    cache_existed, prev_files, prev_config_paths = _load_cache_payload(cache_file, data_dir=base_data)
    code_metas, config_metas = scan_workspace_files(workspace)
    next_files: dict[str, Any] = {}
    entries: list[dict[str, Any]] = []
    parsed_files = cached_files = 0

    for meta in code_metas:
        rel = meta["path"]
        prev = prev_files.get(rel)
        if _is_valid_cache_record(prev) and prev.get("mtime_ns") == meta["mtime_ns"] and prev.get("size") == meta["size"]:
            next_files[rel] = prev
            entries.append(_build_entry_from_record(rel, prev))
            cached_files += 1
            continue
        parsed_pair = _parse_and_record(rel, Path(meta["abs_path"]), meta["mtime_ns"], meta["size"], base_data)
        if parsed_pair is None:
            continue
        next_files[rel], parsed = parsed_pair
        entries.append(parsed)
        parsed_files += 1

    removed = set(prev_files.keys()) - set(next_files.keys())
    next_config_paths = [m["path"] for m in config_metas]
    dirty = (not cache_existed) or parsed_files > 0 or bool(removed) or prev_config_paths != next_config_paths
    if dirty:
        _write_cache_payload(cache_file, next_files, next_config_paths, base_data)

    return {
        "entries": entries, "config_metas": config_metas, "parsed_files": parsed_files,
        "cached_files": cached_files, "cache_hit": not dirty, "cache_path": str(cache_file),
    }


def read_config_files(config_metas: list[dict[str, Any]], data_dir: str | None = None) -> list[dict[str, Any]]:
    """Lê arquivos de configuração (JSON/XML/YAML/TOML) para busca cross-boundary de blast_radius."""
    base_data = Path(data_dir).expanduser().resolve(strict=False) if data_dir else None
    return [
        item for meta in config_metas
        if (item := _read_config_text(meta["path"], Path(meta["abs_path"]), base_data)) is not None
    ]


def _resolve_safe_ws_file(ws_root: Path, rel_path: str, *, data_dir: Path | None = None) -> tuple[str, Path, os.stat_result] | None:
    raw = str(rel_path or "").strip()
    if not raw or "\x00" in raw or raw.startswith(("/", "\\", "~")) or os.path.splitdrive(raw)[0]:
        return None
    raw_parts = raw.replace("\\", "/").split("/")
    if ".." in raw_parts:
        return None
    parts = [p for p in raw_parts if p not in ("", ".")]
    if not parts:
        return None
    cur = ws_root
    for part in parts:
        cur = cur / part
        if _is_link_or_junction(cur) and not _is_within_root(cur, ws_root):
            return None
    if not cur.is_file():
        return None
    norm_rel = "/".join(parts)
    try:
        resolved = cur.resolve(strict=True)
        if not _is_within_root(resolved, ws_root):
            return None
        norm_rel = resolved.relative_to(ws_root).as_posix()
        st = resolved.stat()
    except (OSError, ValueError) as exc:
        append_diagnostic_log("code_intel_cache", f"Falha stat em {norm_rel}: {exc}", data_dir=data_dir)
        return None
    if st.st_size > MAX_FILE_BYTES:
        return None
    return norm_rel, resolved, st


def _resolve_warm_target_key(norm_rel: str, prev_files: dict[str, Any], *, case_insensitive: bool = True) -> str:
    if norm_rel in prev_files or not case_insensitive:
        return norm_rel
    folded = norm_rel.casefold()
    matches = [rel for rel in prev_files if rel.casefold() == folded]
    return matches[0] if len(matches) == 1 else norm_rel


def _load_warm_jit_index(
    ws_root: Path, norm_rel: str, target_path: Path, target_st: os.stat_result,
    prev_files: dict[str, Any], cached_config_paths: list[str],
    *, max_config_files: int, deadline: float, data_dir: Path | None,
    case_insensitive: bool,
) -> dict[str, Any] | None:
    canonical_rel = _resolve_warm_target_key(norm_rel, prev_files, case_insensitive=case_insensitive)
    entries = [
        _build_entry_from_record(rel, rec) for rel, rec in prev_files.items()
        if rel != canonical_rel and _is_valid_cache_record(rec)
    ]
    prev_target = prev_files.get(canonical_rel)
    target_mtime, target_size = int(target_st.st_mtime_ns), int(target_st.st_size)
    if _is_valid_cache_record(prev_target) and prev_target.get("mtime_ns") == target_mtime and prev_target.get("size") == target_size:
        entries.append(_build_entry_from_record(canonical_rel, prev_target))
    else:
        parsed_pair = _parse_and_record(canonical_rel, target_path, target_mtime, target_size, data_dir)
        if parsed_pair is None:
            return None
        entries.append(parsed_pair[1])

    config_files: list[dict[str, Any]] = []
    cfg_cap = max(0, int(max_config_files))
    for cfg_rel in cached_config_paths:
        if len(config_files) >= cfg_cap or time.monotonic() >= deadline:
            break
        resolved_cfg = _resolve_safe_ws_file(ws_root, cfg_rel, data_dir=data_dir)
        if resolved_cfg is None or not is_config_file(resolved_cfg[0]) or resolved_cfg[2].st_size > _MAX_WARM_CONFIG_BYTES:
            continue
        if (item := _read_config_text(resolved_cfg[0], resolved_cfg[1], data_dir)) is not None:
            config_files.append(item)
    return {
        "entries": entries,
        "config_files": config_files,
        "cache_hit": True,
        "target_rel_path": canonical_rel,
        "case_insensitive": case_insensitive,
    }


def load_index_for_jit_fast(
    workspace: str, target_rel_path: str, *, data_dir: str | None = None,
    max_scan_files: int = 1200, max_config_files: int = 32, time_budget_sec: float = 0.06,
) -> dict[str, Any] | None:
    """Fast-path fail-open de leitura do índice AST para [BLAST-RADIUS-JIT] no PreToolUse."""
    start = time.monotonic()
    if not workspace_exists(workspace):
        return None
    ws_root = Path(workspace).expanduser().resolve()
    base_data = Path(data_dir).expanduser().resolve(strict=False) if data_dir else None
    resolved_target = _resolve_safe_ws_file(ws_root, target_rel_path, data_dir=base_data)
    if resolved_target is None or not is_code_file(resolved_target[0]):
        return None
    norm_rel, target_path, target_st = resolved_target
    case_insensitive = os.name == "nt"

    cache_file = workspace_cache_path(workspace, data_dir=data_dir)
    cache_existed, prev_files, cached_config_paths = _load_cache_payload(cache_file, data_dir=base_data)
    deadline = start + float(time_budget_sec)
    if cache_existed:
        return _load_warm_jit_index(
            ws_root, norm_rel, target_path, target_st, prev_files, cached_config_paths,
            max_config_files=max_config_files, deadline=deadline, data_dir=base_data,
            case_insensitive=case_insensitive,
        )

    scan_cap = max(0, int(max_scan_files))
    if scan_cap == 0 or time_budget_sec <= 0:
        return None
    scanned = _scan_workspace_bounded(ws_root, max_scan_files=scan_cap, deadline=deadline)
    if scanned is None:
        return None
    code_metas, config_metas = scanned
    next_files: dict[str, Any] = {}
    entries: list[dict[str, Any]] = []
    for meta in code_metas:
        if time.monotonic() >= deadline:
            return None
        parsed_pair = _parse_and_record(meta["path"], Path(meta["abs_path"]), meta["mtime_ns"], meta["size"], base_data)
        if parsed_pair is not None:
            next_files[meta["path"]], parsed = parsed_pair
            entries.append(parsed)

    config_files: list[dict[str, Any]] = []
    for meta in config_metas[: max(0, int(max_config_files))]:
        if time.monotonic() >= deadline:
            return None
        if (item := _read_config_text(meta["path"], Path(meta["abs_path"]), base_data)) is not None:
            config_files.append(item)
    if time.monotonic() >= deadline:
        return None
    _write_cache_payload(cache_file, next_files, [m["path"] for m in config_metas], base_data)
    return {
        "entries": entries,
        "config_files": config_files,
        "cache_hit": False,
        "target_rel_path": norm_rel,
        "case_insensitive": case_insensitive,
    }

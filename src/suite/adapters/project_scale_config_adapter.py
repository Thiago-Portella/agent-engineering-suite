# Role: adapter
"""Adaptador SQLite RO para carregar configurações de escala de project_meta com clamping seguro."""

from __future__ import annotations

import json, logging, math, os, sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, SchemaDowngradeError

_LOGGER = logging.getLogger(__name__)
_VERIFY_TIMEOUT_BOUNDS, _STATIC_TIMEOUT_BOUNDS, _SMOKE_TIMEOUT_BOUNDS = (15.0, 900.0), (15.0, 600.0), (5.0, 180.0)
_MAX_FILE_MB_BOUNDS, _JIT_DEDUP_TTL_BOUNDS = (1.0, 50.0), (60.0, 86400.0)
_TRUE_TOKENS, _FALSE_TOKENS = frozenset({"true", "1", "yes", "on"}), frozenset({"false", "0", "no", "off"})
_WILDCARD_CHARS = frozenset("*?[]")
_MAX_GLOB_LEN, _MAX_EXEMPT_GLOBS = 256, 64
_META_KEYS: tuple[str, ...] = (
    "verify_timeout_sec", "static_timeout_sec", "smoke_timeout_sec",
    "auto_checkpoint", "auto_checkpoint_max_file_mb", "jit_dedup_ttl_sec", "hygiene_exempt_globs",
)
_META_QUERY = f"SELECT key, value FROM project_meta WHERE key IN ({','.join('?' for _ in _META_KEYS)});"
_DEFAULT_CONNECT_RO = ProjectDbCoreAdapter.connect_ro
_SCALE_CONFIG_CACHE_MAX = 64
_SCALE_CONFIG_CACHE: dict[str, tuple[tuple[int, ...], ProjectScaleConfig]] = {}


@dataclass(frozen=True)
class ProjectScaleConfig:
    """Limites e timeouts de escala por projeto carregados de project_meta com defaults seguros."""

    verify_timeout_sec: float = 180.0
    static_timeout_sec: float = 60.0
    smoke_timeout_sec: float = 15.0
    auto_checkpoint: bool = True
    auto_checkpoint_max_file_mb: float = 5.0
    jit_dedup_ttl_sec: float = 2700.0
    hygiene_exempt_globs: tuple[str, ...] = ()


def _parse_clamped_float(raw: Any, default: float, bounds: tuple[float, float]) -> float:
    """Converte valor em float finito com clamp em bounds; bool/NaN/inf/inválido retorna default."""
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return default
        try:
            val = float(text)
        except ValueError as exc:
            _LOGGER.debug("Ignorando float inválido em project_meta: %s", exc)
            return default
    else:
        return default
    if not math.isfinite(val):
        return default
    return max(bounds[0], min(bounds[1], val))


def _parse_bool(raw: Any, default: bool) -> bool:
    """Converte valor de project_meta em booleano explícito; tokens desconhecidos preservam default."""
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    token = str(raw).strip().lower()
    if token in _FALSE_TOKENS:
        return False
    if token in _TRUE_TOKENS:
        return True
    return default


def _is_concrete_segment(segment: str) -> bool:
    return bool(segment) and not any(ch in _WILDCARD_CHARS for ch in segment)


def _normalize_hygiene_exempt_glob(pattern: Any) -> str | None:
    """Normaliza glob relativo POSIX para isenção de hygiene ou retorna None se inseguro (fail-closed)."""
    if not isinstance(pattern, str) or any(ch in pattern for ch in ("\x00", "\r", "\n")):
        return None
    posix = pattern.strip().replace("\\", "/")
    if not posix or len(posix) > _MAX_GLOB_LEN or posix.startswith("/") or ":" in posix:
        return None
    while posix.startswith("./"):
        posix = posix[2:]
    if posix.endswith("/"):
        posix = posix[:-1]
    parts: list[str] = []
    for part in posix.split("/"):
        if part in ("", ".", ".."):
            return None
        if parts and part == "**" and parts[-1] == "**":
            continue
        parts.append(part)
    has_wildcard = any(ch in _WILDCARD_CHARS for ch in posix)
    if has_wildcard and not any(_is_concrete_segment(seg) for seg in parts[:-1]):
        return None
    return "/".join(parts)


def is_safe_hygiene_exempt_glob(pattern: str) -> bool:
    """Retorna True somente se pattern for glob relativo seguro com escopo concreto."""
    return _normalize_hygiene_exempt_glob(pattern) is not None


def _parse_hygiene_exempt_globs(raw: Any) -> tuple[str, ...]:
    """Lê JSON list ou CSV de globs de isenção aplicando validação estrita fail-closed por item."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                _LOGGER.debug("Ignorando JSON inválido em hygiene_exempt_globs: %s", exc)
                return ()
            if not isinstance(parsed, list):
                return ()
            items: list[Any] = parsed
        else:
            items = text.split(",")
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return ()

    result: list[str] = []
    seen: set[str] = set()
    for entry in items:
        norm = _normalize_hygiene_exempt_glob(entry)
        if norm is None or norm in seen:
            continue
        seen.add(norm)
        result.append(norm)
        if len(result) >= _MAX_EXEMPT_GLOBS:
            break
    return tuple(result)


def _stat_pair(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError as exc:
        _LOGGER.debug("Arquivo de store ausente ou ilegível '%s': %s", path.name, exc)
        return None
    return (st.st_mtime_ns, st.st_size)


def _store_stat_fingerprint(ws_path: Path) -> tuple[int, ...] | None:
    """Retorna fingerprint (mtime_ns, size) de project.db, project.db-wal e project.sql, ou None se ausentes."""
    db_path = ProjectDbCoreAdapter.project_db_path(ws_path)
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws_path)
    db_st = _stat_pair(db_path)
    sql_st = _stat_pair(sql_path)
    if db_st is None and sql_st is None:
        return None
    wal_st = _stat_pair(db_path.with_name("project.db-wal"))
    return (*(db_st or (-1, -1)), *(wal_st or (-1, -1)), *(sql_st or (-1, -1)))


def load_project_scale_config(workspace: str | Path) -> ProjectScaleConfig:
    """Lê configurações de escala de project_meta em modo RO sem criar banco; falha retorna defaults."""
    defaults = ProjectScaleConfig()
    if not workspace:
        return defaults
    ws_path = Path(os.path.abspath(os.path.expanduser(str(workspace))))
    fingerprint = _store_stat_fingerprint(ws_path)
    if fingerprint is None:
        return defaults
    cache_key = str(ProjectDbCoreAdapter.project_db_path(ws_path).parent.parent)
    use_cache = ProjectDbCoreAdapter.connect_ro == _DEFAULT_CONNECT_RO
    if use_cache:
        cached = _SCALE_CONFIG_CACHE.get(cache_key)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
    meta: dict[str, Any] = {}
    try:
        with closing(ProjectDbCoreAdapter.connect_ro(ws_path)) as conn:
            for row in conn.execute(_META_QUERY, _META_KEYS).fetchall():
                meta[str(row[0])] = row[1]
    except (SchemaDowngradeError, sqlite3.Error, OSError, ValueError) as exc:
        _LOGGER.warning("Falha ao ler project_scale_config de '%s': %s", workspace, exc)
        append_diagnostic_log("project_scale_config", f"Falha ao ler project_scale_config de '{workspace}': {exc}")
        return defaults
    cfg = ProjectScaleConfig(
        verify_timeout_sec=_parse_clamped_float(meta.get("verify_timeout_sec"), defaults.verify_timeout_sec, _VERIFY_TIMEOUT_BOUNDS),
        static_timeout_sec=_parse_clamped_float(meta.get("static_timeout_sec"), defaults.static_timeout_sec, _STATIC_TIMEOUT_BOUNDS),
        smoke_timeout_sec=_parse_clamped_float(meta.get("smoke_timeout_sec"), defaults.smoke_timeout_sec, _SMOKE_TIMEOUT_BOUNDS),
        auto_checkpoint=_parse_bool(meta.get("auto_checkpoint"), defaults.auto_checkpoint),
        auto_checkpoint_max_file_mb=_parse_clamped_float(meta.get("auto_checkpoint_max_file_mb"), defaults.auto_checkpoint_max_file_mb, _MAX_FILE_MB_BOUNDS),
        jit_dedup_ttl_sec=_parse_clamped_float(meta.get("jit_dedup_ttl_sec"), defaults.jit_dedup_ttl_sec, _JIT_DEDUP_TTL_BOUNDS),
        hygiene_exempt_globs=_parse_hygiene_exempt_globs(meta.get("hygiene_exempt_globs")),
    )
    if use_cache:
        if len(_SCALE_CONFIG_CACHE) >= _SCALE_CONFIG_CACHE_MAX:
            _SCALE_CONFIG_CACHE.clear()
        _SCALE_CONFIG_CACHE[cache_key] = (_store_stat_fingerprint(ws_path) or fingerprint, cfg)
    return cfg


def resolve_workspace_relative_path(workspace: str | Path, file_path: str | Path) -> str:
    """Resolve file_path relativo sob workspace quando não for absoluto (sem vazar arquivos do CWD)."""
    ws_str = str(workspace or "").strip()
    fp_str = str(file_path or "")
    if not ws_str or not fp_str:
        return fp_str
    fp_obj = Path(fp_str)
    if fp_obj.is_absolute():
        return fp_str
    return str(Path(ws_str) / fp_obj)


def normalize_and_contain_gate_target(file_path: Any, workspace: str | None = None) -> str:
    """Valida, confina em workspace (quando informado) e normaliza '..' para check-gates/check_code_gates."""
    if not isinstance(file_path, str) or not file_path.strip() or "\x00" in file_path:
        raise ValueError("Caminho inválido para check_code_gates.")
    raw_fp = file_path.strip()
    fp_obj = Path(raw_fp)
    ws_str = str(workspace or "").strip()
    if ws_str:
        ws_root = Path(ws_str).resolve()
        candidate = (fp_obj if fp_obj.is_absolute() else (ws_root / fp_obj)).resolve()
        if not candidate.is_relative_to(ws_root):
            raise ValueError("Caminho fora do workspace informado.")
        return candidate.relative_to(ws_root).as_posix()
    return str(fp_obj.resolve())

# Role: adapter
"""Auto-reparo de .agents/project.db por hash/versão de schema com trava anti-downgrade e backups em $PLUGIN_DATA."""

from __future__ import annotations

import hashlib, logging, os, shutil, sqlite3, tempfile, time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from suite.adapters.plugin_data_paths import append_diagnostic_log, project_db_backups_dir, project_sql_state_dir
from suite.policies.change_impact_policy import is_schema_downgrade_risk, parse_project_sql_versions
from suite.policies.project_schema_ddl import DUMP_TABLE_ORDER, PROJECT_DB_USER_VERSION, PROJECT_SCHEMA_COLUMN_MIGRATIONS

_LOGGER = logging.getLogger(__name__)
_MAX_BACKUPS_PER_WORKSPACE, _MTIME_EPSILON_SEC = 8, 0.01
_REPLACE_ATTEMPTS, _REPLACE_BACKOFF_SEC = 5, 0.02
_REQUIRED_TABLES: frozenset[str] = frozenset(tbl for tbl, _, _ in DUMP_TABLE_ORDER)
_REQUIRED_COLUMNS_BY_TABLE: dict[str, frozenset[str]] = {}
for _tbl, _col, _ in PROJECT_SCHEMA_COLUMN_MIGRATIONS:
    _REQUIRED_COLUMNS_BY_TABLE[_tbl] = _REQUIRED_COLUMNS_BY_TABLE.get(_tbl, frozenset()) | {_col}
_SYNC_CHECK_CACHE_MAX = 256
_SYNC_CHECK_CACHE: dict[tuple[Any, ...], bool] = {}

class SchemaDowngradeError(ValueError):
    """Sinaliza bloqueio fail-closed ao detectar project.db ou project.sql de versão superior."""

def _sql_is_newer(db_path: Path, sql_path: Path) -> bool:
    if not sql_path.is_file(): return False
    if not db_path.is_file(): return True
    try:
        db_mtime = db_path.stat().st_mtime
        wal_path = Path(f"{db_path}-wal")
        try:
            wal_st = wal_path.stat()
            db_mtime = max(db_mtime, wal_st.st_mtime if wal_st.st_size > 0 else db_path.stat().st_mtime)
        except FileNotFoundError:
            db_mtime = max(db_mtime, db_path.stat().st_mtime)
        return sql_path.stat().st_mtime > db_mtime + _MTIME_EPSILON_SEC
    except OSError as exc:
        _LOGGER.debug("Falha transitória ao comparar mtime de '%s': %s", db_path.name, exc)
        return True

def _sync_check_cache_key(
    db_path: Path, sql_path: Path, expected_user_version: int, deferred_pending: bool
) -> tuple[Any, ...] | None:
    try: db_st, sql_st = db_path.stat(), sql_path.stat()
    except OSError as exc:
        _LOGGER.debug("Falha transitória ao inspecionar stat de '%s': %s", db_path.name, exc); return None
    if db_st.st_ino == 0 or sql_st.st_ino == 0: return None
    wal_path, wal_sig = Path(f"{db_path}-wal"), None
    if wal_path.is_file():
        try: wal_st = wal_path.stat()
        except OSError as exc:
            _LOGGER.debug("Falha transitória ao inspecionar WAL '%s': %s", wal_path.name, exc); return None
        wal_sig = (wal_st.st_mtime_ns, wal_st.st_size)
    state_file, state_sig = _state_file_path(db_path), None
    if state_file.is_file():
        try: state_st = state_file.stat()
        except OSError as exc:
            _LOGGER.debug("Falha transitória ao inspecionar estado '%s': %s", state_file.name, exc); return None
        if state_st.st_ino == 0: return None
        state_sig = (state_st.st_dev, state_st.st_ino, state_st.st_size, state_st.st_mtime_ns)
    return (
        (os.path.normcase(os.path.abspath(str(db_path))), db_st.st_dev, db_st.st_ino, db_st.st_size, db_st.st_mtime_ns),
        (sql_st.st_dev, sql_st.st_ino, sql_st.st_size, sql_st.st_mtime_ns), wal_sig, state_sig, expected_user_version,
        deferred_pending,
    )

def _remember_sync_ok(cache_key: tuple[Any, ...]) -> None:
    if len(_SYNC_CHECK_CACHE) >= _SYNC_CHECK_CACHE_MAX: _SYNC_CHECK_CACHE.clear()
    _SYNC_CHECK_CACHE[cache_key] = False

def _invalidate_sync_cache(db_path: Path) -> None:
    if not _SYNC_CHECK_CACHE: return
    resolved = os.path.normcase(os.path.abspath(str(db_path)))
    for key in [k for k in _SYNC_CHECK_CACHE if k[0][0] == resolved]: _SYNC_CHECK_CACHE.pop(key, None)

def compute_sql_sha256(sql_path: Path) -> str:
    """Calcula o SHA-256 determinístico do conteúdo bruto de .agents/project.sql."""
    return hashlib.sha256(sql_path.read_bytes()).hexdigest() if sql_path.is_file() else ""

def workspace_state_key(db_path: Path) -> str:
    """Deriva chave curta estável do workspace canônico (pai de .agents/) para isolar estado em $PLUGIN_DATA."""
    ws_root = db_path.parent.parent.resolve(strict=False)
    return hashlib.sha256(os.path.normcase(str(ws_root)).encode("utf-8")).hexdigest()[:16]

def _state_file_path(db_path: Path) -> Path:
    return project_sql_state_dir() / f"{workspace_state_key(db_path)}.sha256"

def _deferred_marker_path(db_path: Path) -> Path:
    return project_sql_state_dir() / f"{workspace_state_key(db_path)}.deferred"

def has_deferred_sql_pending(db_path: Path) -> bool:
    """Indica se há escritas em .agents/project.db pendentes de exportação para .agents/project.sql."""
    return _deferred_marker_path(db_path).is_file()

def mark_deferred_sql_pending(db_path: Path) -> None:
    """Registra em $PLUGIN_DATA que .agents/project.db possui alterações diferidas ainda não exportadas."""
    marker = _deferred_marker_path(db_path)
    if not marker.is_file():
        _atomic_write_text(marker, "1\n")
    _invalidate_sync_cache(db_path)

def clear_deferred_sql_pending(db_path: Path) -> None:
    """Remove marcador de exportação diferida após sincronizar ou reconstruir .agents/project.sql."""
    marker = _deferred_marker_path(db_path)
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            marker.unlink(missing_ok=True)
            break
        except PermissionError:
            if attempt >= _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_BACKOFF_SEC)
    _invalidate_sync_cache(db_path)

def _atomic_write_text(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path, replaced = Path(tmp_name), False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle: handle.write(text)
        for attempt in range(_REPLACE_ATTEMPTS):
            try: os.replace(tmp_path, target); replaced = True; return
            except PermissionError:
                if attempt >= _REPLACE_ATTEMPTS - 1: raise
                time.sleep(_REPLACE_BACKOFF_SEC)
    finally:
        if not replaced:
            try: tmp_path.unlink(missing_ok=True)
            except OSError as exc: _LOGGER.debug("Falha transitória ao limpar temporário '%s': %s", tmp_path.name, exc)

def record_applied_sql_sha256(db_path: Path, sql_path: Path) -> None:
    """Persiste atomicamente em $PLUGIN_DATA o SHA-256 do .agents/project.sql sincronizado no .db."""
    if not sql_path.is_file() or not (digest := compute_sql_sha256(sql_path)): return
    _atomic_write_text(_state_file_path(db_path), digest + "\n"); clear_deferred_sql_pending(db_path)

def read_applied_sql_sha256(db_path: Path) -> str:
    """Lê o último SHA-256 registrado em $PLUGIN_DATA para o workspace do db_path (ou '' se ausente)."""
    state_file = _state_file_path(db_path)
    if not state_file.is_file(): return ""
    try: return state_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        _LOGGER.debug("Falha transitória ao ler estado SHA-256 '%s': %s", state_file.name, exc); return ""

def _cleanup_backup_target(target: Path) -> None:
    for candidate in (target, Path(f"{target}-wal"), Path(f"{target}-shm")):
        try: candidate.unlink(missing_ok=True)
        except OSError as exc: _LOGGER.debug("Falha transitória ao limpar backup parcial '%s': %s", candidate.name, exc)

def _snapshot_sqlite_backup(db_path: Path, target: Path) -> bool:
    """Captura snapshot consistente via SQLite Online Backup API preservando frames WAL não checkpointados."""
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(db_path)); src_conn.execute("PRAGMA busy_timeout = 2000;")
        dst_conn = sqlite3.connect(str(target)); src_conn.backup(dst_conn); return True
    except (sqlite3.Error, OSError) as exc:
        _LOGGER.debug("Fallback para cópia bruta no backup de '%s': %s", db_path.name, exc); return False
    finally:
        for label, conn in (("destino", dst_conn), ("origem", src_conn)):
            if conn is not None:
                try: conn.close()
                except sqlite3.Error as exc: _LOGGER.debug("Erro ao fechar conexão de %s '%s': %s", label, target.name, exc)

def backup_obsolete_project_db(db_path: Path) -> Path | None:
    """Salva cópia segura de .agents/project.db em $PLUGIN_DATA antes da reconstrução e poda excessos."""
    if not db_path.is_file(): return None
    backups_dir = project_db_backups_dir(); backups_dir.mkdir(parents=True, exist_ok=True)
    key, ts_ms = workspace_state_key(db_path), int(time.time() * 1000)
    target, suffix = backups_dir / f"{key}_{ts_ms}.db", 1
    while target.exists():
        target = backups_dir / f"{key}_{ts_ms}_{suffix}.db"; suffix += 1
    if not _snapshot_sqlite_backup(db_path, target):
        _cleanup_backup_target(target)
        try: shutil.copy2(db_path, target)
        except OSError: _cleanup_backup_target(target); raise

    def _sort_key(path: Path) -> tuple[int, str]:
        try: return (path.stat().st_mtime_ns, path.name)
        except OSError: return (0, path.name)

    for stale in sorted(backups_dir.glob(f"{key}_*.db"), key=_sort_key, reverse=True)[_MAX_BACKUPS_PER_WORKSPACE:]:
        try: stale.unlink(missing_ok=True)
        except OSError as exc: _LOGGER.debug("Falha transitória ao podar backup '%s': %s", stale.name, exc)
    return target

def _open_probe_ro(db_path: Path) -> sqlite3.Connection:
    encoded = quote(Path(os.path.abspath(str(db_path))).as_posix(), safe="/:")
    conn = sqlite3.connect(f"file://{encoded if encoded.startswith('/') else '/' + encoded}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only = ON;"); conn.execute("PRAGMA busy_timeout = 2000;"); return conn
    except Exception: conn.close(); raise

def _probe_db_user_version(db_path: Path) -> int | None:
    if not db_path.is_file(): return None
    try:
        with closing(_open_probe_ro(db_path)) as conn:
            row = conn.execute("PRAGMA user_version;").fetchone()
            return int(row[0]) if row is not None else None
    except (sqlite3.Error, OSError, ValueError) as exc:
        _LOGGER.debug("Não foi possível ler PRAGMA user_version de '%s': %s", db_path.name, exc); return None

def _probe_sql_user_version(sql_path: Path) -> int | None:
    if not sql_path.is_file(): return None
    try:
        with sql_path.open("rb") as fh: header = fh.read(512).decode("utf-8", errors="replace")
    except OSError as exc:
        _LOGGER.debug("Não foi possível ler cabeçalho SQL de '%s': %s", sql_path.name, exc); return None
    _, sql_ver = parse_project_sql_versions(header)
    return sql_ver

def _raise_if_downgrade(db_ver: int | None, sql_ver: int | None, expected_user_version: int) -> None:
    if is_schema_downgrade_risk(db_user_version=db_ver, sql_user_version=sql_ver, expected_user_version=expected_user_version):
        msg = f"Recusado downgrade de schema: db_user_version={db_ver}, sql_user_version={sql_ver}, expected={expected_user_version}"
        try: append_diagnostic_log("schema_anti_downgrade", msg)
        except OSError as exc: _LOGGER.debug("Falha ao registrar log anti-downgrade: %s", exc)
        raise SchemaDowngradeError(msg)

def assert_no_schema_downgrade(
    db_path: Path, sql_path: Path, expected_user_version: int = PROJECT_DB_USER_VERSION, *, conn: sqlite3.Connection | None = None
) -> None:
    """Recusa fail-closed qualquer operação sobre project.db ou project.sql de versão superior."""
    row = conn.execute("PRAGMA user_version;").fetchone() if conn is not None else None
    db_ver = (int(row[0]) if row is not None else None) if conn is not None else _probe_db_user_version(db_path)
    _raise_if_downgrade(db_ver, _probe_sql_user_version(sql_path), expected_user_version)

def is_db_divergent_from_sql(
    db_path: Path, sql_path: Path, expected_user_version: int = PROJECT_DB_USER_VERSION
) -> bool:
    """Detecta divergência estrutural, de versão ou de SHA-256 entre project.db e project.sql sem escrever no repo."""
    has_sql, has_db = sql_path.is_file(), db_path.is_file()
    if not has_sql:
        if has_db: _raise_if_downgrade(_probe_db_user_version(db_path), None, expected_user_version)
        return False
    if not has_db: _raise_if_downgrade(None, _probe_sql_user_version(sql_path), expected_user_version); return True
    deferred_pending = has_deferred_sql_pending(db_path)
    cache_key = _sync_check_cache_key(db_path, sql_path, expected_user_version, deferred_pending)
    if cache_key is not None and cache_key in _SYNC_CHECK_CACHE: return _SYNC_CHECK_CACHE[cache_key]
    sql_ver = _probe_sql_user_version(sql_path); _raise_if_downgrade(None, sql_ver, expected_user_version)
    try:
        with closing(_open_probe_ro(db_path)) as conn:
            row = conn.execute("PRAGMA user_version;").fetchone()
            db_ver = int(row[0]) if row is not None else 0
            _raise_if_downgrade(db_ver, sql_ver, expected_user_version)
            if db_ver < expected_user_version: return True
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table';").fetchall()}
            if not _REQUIRED_TABLES.issubset(tables): return True
            for table, req_cols in _REQUIRED_COLUMNS_BY_TABLE.items():
                if not req_cols.issubset({str(r[1]) for r in conn.execute(f"PRAGMA table_info({table});").fetchall()}): return True
    except SchemaDowngradeError: raise
    except (sqlite3.Error, OSError, ValueError) as exc:
        _LOGGER.debug("Divergência estrutural ou erro ao inspecionar '%s': %s", db_path.name, exc); return True
    if not deferred_pending:
        applied_sha = read_applied_sql_sha256(db_path)
        if applied_sha and applied_sha != compute_sql_sha256(sql_path): return True
    if cache_key is not None: _remember_sync_ok(cache_key)
    return False

def _should_repair_by_mtime(db_path: Path, sql_path: Path, check_sql_mtime: bool) -> bool:
    return check_sql_mtime and not has_deferred_sql_pending(db_path) and _sql_is_newer(db_path, sql_path)

def _needs_repair(db_path: Path, sql_path: Path, expected_user_version: int, *, check_sql_mtime: bool) -> bool:
    return _should_repair_by_mtime(db_path, sql_path, check_sql_mtime) or is_db_divergent_from_sql(db_path, sql_path, expected_user_version)

def ensure_schema_synced_with_repair(
    db_path: Path, sql_path: Path, expected_user_version: int = PROJECT_DB_USER_VERSION,
    *, force: bool = False, rebuild_fn: Callable[[Path, Path], None] | None = None, check_sql_mtime: bool = False,
) -> bool:
    """Serializa via lock (double-checked) backup em $PLUGIN_DATA e rebuild de .agents/project.db quando divergente."""
    if not sql_path.is_file():
        if db_path.is_file(): assert_no_schema_downgrade(db_path, sql_path, expected_user_version)
        return False
    if not force and not _needs_repair(db_path, sql_path, expected_user_version, check_sql_mtime=check_sql_mtime): return False
    from suite.adapters import project_db_core_adapter as _core_adapter
    with _core_adapter._project_store_lock(db_path.parent):
        if not sql_path.is_file():
            if db_path.is_file(): assert_no_schema_downgrade(db_path, sql_path, expected_user_version)
            return False
        _invalidate_sync_cache(db_path)
        checked_in_lock = False
        if not force and not _should_repair_by_mtime(db_path, sql_path, check_sql_mtime):
            if not is_db_divergent_from_sql(db_path, sql_path, expected_user_version): return False
            checked_in_lock = True
        if not checked_in_lock: assert_no_schema_downgrade(db_path, sql_path, expected_user_version)
        if db_path.is_file(): backup_obsolete_project_db(db_path)
        (rebuild_fn if rebuild_fn is not None else _core_adapter._rebuild_db_unlocked)(db_path, sql_path)
        _invalidate_sync_cache(db_path); record_applied_sql_sha256(db_path, sql_path); return True

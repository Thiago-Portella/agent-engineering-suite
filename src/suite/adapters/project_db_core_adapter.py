# Role: adapter
"""Adaptador SQLite WAL + dump determinístico .agents/project.sql para estado estruturado de projeto."""

from __future__ import annotations

import logging, math, os, re, sqlite3, tempfile, time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

from suite.adapters.project_schema_repair_adapter import (
    SchemaDowngradeError as SchemaDowngradeError, _raise_if_downgrade, _sql_is_newer,
    assert_no_schema_downgrade, compute_sql_sha256, ensure_schema_synced_with_repair,
    has_deferred_sql_pending, is_db_divergent_from_sql, mark_deferred_sql_pending,
    read_applied_sql_sha256, record_applied_sql_sha256,
)
from suite.adapters.repo_root_adapter import is_secondary_git_worktree, resolve_project_store_root
from suite.policies.project_schema_ddl import (
    DUMP_TABLE_ORDER,
    PROJECT_DB_USER_VERSION,
    PROJECT_SCHEMA_COLUMN_MIGRATIONS,
    PROJECT_SCHEMA_SQL,
    PROJECT_SCHEMA_VERSION,
)
from suite.policies.project_sql_policy import validate_readonly_sql

_LOGGER = logging.getLogger(__name__)
_PROJECT_DB_USER_VERSION = PROJECT_DB_USER_VERSION
_REPLACE_ATTEMPTS, _REPLACE_BACKOFF_SEC = 5, 0.02
_LOCK_STALE_SEC, _LOCK_TIMEOUT_SEC, _LOCK_POLL_SEC = 30.0, 5.0, 0.02
_DbStatKey = tuple[str, int, int, int, int, tuple[int, int] | None]
_INITIALIZED_PROJECT_DBS: set[_DbStatKey] = set()
_LAST_SQL_EXPORT: dict[str, tuple[int, int, str]] = {}

def _resolve_root(workspace: str | Path, *, prefer_canonical: bool = False) -> Path: return Path(resolve_project_store_root(workspace, prefer_canonical=prefer_canonical))
def _db_stat_key(db_path: Path) -> _DbStatKey | None:
    try: st = db_path.stat()
    except OSError as exc:
        _LOGGER.debug("Falha transitória ao inspecionar '%s': %s", db_path.name, exc); return None
    if st.st_ino == 0: return None
    wal_path, wal_sig = Path(f"{db_path}-wal"), None
    if wal_path.is_file():
        try: wal_st = wal_path.stat(); wal_sig = (wal_st.st_mtime_ns, wal_st.st_size) if wal_st.st_size > 0 else None
        except OSError as exc:
            _LOGGER.debug("Falha transitória ao inspecionar WAL '%s': %s", wal_path.name, exc); return None
    return (os.path.normcase(os.path.abspath(str(db_path))), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, wal_sig)
def _remember_sql_export(sql_key: str, entry: tuple[int, int, str]) -> None:
    if len(_LAST_SQL_EXPORT) >= 64: _LAST_SQL_EXPORT.clear()
    _LAST_SQL_EXPORT[sql_key] = entry
def _is_db_initialized(db_path: Path) -> bool: return db_path.is_file() and (key := _db_stat_key(db_path)) is not None and key in _INITIALIZED_PROJECT_DBS
def _mark_db_initialized(db_path: Path) -> None:
    if db_path.is_file() and (key := _db_stat_key(db_path)) is not None:
        if len(_INITIALIZED_PROJECT_DBS) >= 256: _INITIALIZED_PROJECT_DBS.clear()
        _INITIALIZED_PROJECT_DBS.add(key)
def _unlink_best_effort(target: Path) -> None:
    try: target.unlink(missing_ok=True)
    except OSError as exc: _LOGGER.debug("Falha transitória ao remover '%s': %s", target.name, exc)
def _remove_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"): _unlink_best_effort(Path(f"{db_path}{suffix}"))
def _replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(_REPLACE_ATTEMPTS):
        try: os.replace(src, dst); return
        except PermissionError:
            if attempt >= _REPLACE_ATTEMPTS - 1: raise
            time.sleep(_REPLACE_BACKOFF_SEC)

@contextmanager
def _project_store_lock(store_dir: Path) -> Iterator[None]:
    """Serializa rebuild e exportação via lock exclusivo com limpeza de lock órfão."""
    store_dir.mkdir(parents=True, exist_ok=True)
    lock_path, deadline = store_dir / ".project_db.lock", time.monotonic() + _LOCK_TIMEOUT_SEC
    while True:
        try: os.close(os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)); break
        except FileExistsError:
            try:
                if lock_path.is_file() and (time.time() - lock_path.stat().st_mtime) > _LOCK_STALE_SEC:
                    lock_path.unlink(missing_ok=True); continue
            except OSError as exc: _LOGGER.debug("Lock '%s' alterado durante checagem de órfão: %s", lock_path.name, exc)
            if time.monotonic() >= deadline: raise TimeoutError(f"Tempo esgotado aguardando lock '{lock_path.name}'.")
            time.sleep(_LOCK_POLL_SEC)
    try: yield
    finally: _unlink_best_effort(lock_path)

def _sql_literal(value: Any) -> str:
    if value is None: return "NULL"
    if isinstance(value, bool): return "1" if value else "0"
    if isinstance(value, int): return str(value)
    if isinstance(value, float): return repr(value) if math.isfinite(value) else "NULL"
    if isinstance(value, (bytes, bytearray, memoryview)): return f"X'{bytes(value).hex()}'"
    return "'" + str(value).replace("\x00", "").replace("'", "''") + "'"

def _open_file_ro(db_path: Path) -> sqlite3.Connection:
    encoded = quote(Path(os.path.abspath(str(db_path))).as_posix(), safe="/:")
    conn = sqlite3.connect(f"file://{encoded if encoded.startswith('/') else '/' + encoded}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;"); conn.execute("PRAGMA busy_timeout = 5000;")
        return conn
    except Exception: conn.close(); raise

def _configure_rw_connection(conn: sqlite3.Connection, *, init_wal: bool = False) -> sqlite3.Connection:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous = OFF;" if os.environ.get("PYTEST_CURRENT_TEST") else "PRAGMA synchronous = NORMAL;")
    if init_wal: conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;"); conn.execute("PRAGMA busy_timeout = 5000;")
    return conn

def _ensure_v11_schema(conn: sqlite3.Connection) -> None:
    from suite.adapters.review_verification_adapter import ensure_v11_schema_columns
    ensure_v11_schema_columns(conn)
def _load_schema_and_sql(conn: sqlite3.Connection, sql_path: Path | None, label: str) -> None:
    conn.executescript(PROJECT_SCHEMA_SQL); conn.execute("PRAGMA foreign_keys = OFF;")
    if sql_path is not None and sql_path.is_file():
        if (sql_body := sql_path.read_text(encoding="utf-8")).strip(): conn.executescript(sql_body)
    _ensure_v11_schema(conn); conn.execute(f"PRAGMA user_version = {_PROJECT_DB_USER_VERSION};"); conn.execute("PRAGMA foreign_keys = ON;")
    if fk_issues := conn.execute("PRAGMA foreign_key_check;").fetchall():
        raise sqlite3.IntegrityError(f"Violações de chave estrangeira ao carregar '{label}': {len(fk_issues)}")

def _open_memory_ro(sql_path: Path | None) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        _load_schema_and_sql(conn, sql_path, sql_path.name if sql_path else ":memory:")
        conn.execute("PRAGMA query_only = ON;"); return conn
    except Exception: conn.close(); raise

def _rebuild_db_unlocked(db_path: Path, sql_path: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".project_rebuild_", suffix=".db", dir=str(db_path.parent))
    os.close(fd); tmp_path, replaced = Path(tmp_name), False
    try:
        with closing(sqlite3.connect(str(tmp_path))) as conn:
            if os.environ.get("PYTEST_CURRENT_TEST"): conn.execute("PRAGMA synchronous = OFF;")
            _load_schema_and_sql(conn, sql_path, db_path.name)
            conn.execute("PRAGMA journal_mode = WAL;"); conn.execute("PRAGMA wal_checkpoint(TRUNCATE);"); conn.commit()
        _remove_sidecars(tmp_path); _replace_with_retry(tmp_path, db_path); replaced = True
        _remove_sidecars(db_path); _mark_db_initialized(db_path); record_applied_sql_sha256(db_path, sql_path)
    finally:
        if not replaced: _remove_sidecars(tmp_path); _unlink_best_effort(tmp_path)

def _rebuild_db_atomically(db_path: Path, sql_path: Path) -> None:
    with _project_store_lock(db_path.parent): _rebuild_db_unlocked(db_path, sql_path)

def _write_sql_payload(sql_path: Path, payload: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".project_dump_", suffix=".sql", dir=str(sql_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle: handle.write(payload)
        _replace_with_retry(tmp_path, sql_path)
    finally: _unlink_best_effort(tmp_path)

def _ensure_missing_schema_columns(conn: sqlite3.Connection) -> bool:
    """Aplica idempotentemente colunas ausentes de PROJECT_SCHEMA_COLUMN_MIGRATIONS em bancos na mesma user_version."""
    existing_tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table';").fetchall()}
    cols_cache: dict[str, set[str]] = {}
    migrated = False
    for table_name, column_name, alter_sql in PROJECT_SCHEMA_COLUMN_MIGRATIONS:
        if table_name not in existing_tables:
            continue
        cols = cols_cache.get(table_name)
        if cols is None:
            safe_tbl = table_name.replace('"', '""')
            cols = {str(r[1]) for r in conn.execute(f'PRAGMA table_info("{safe_tbl}");').fetchall()}
            cols_cache[table_name] = cols
        if column_name not in cols:
            conn.execute(alter_sql)
            cols.add(column_name)
            migrated = True
    return migrated


def _open_initialized_rw(db_path: Path) -> sqlite3.Connection:
    if _is_db_initialized(db_path):
        conn = sqlite3.connect(str(db_path))
        try: return _configure_rw_connection(conn)
        except Exception: conn.close(); raise
    existed = db_path.is_file()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        _configure_rw_connection(conn, init_wal=not existed)
        if existed:
            cur_ver = int(conn.execute("PRAGMA user_version;").fetchone()[0])
            _raise_if_downgrade(cur_ver, None, _PROJECT_DB_USER_VERSION)
            if cur_ver == _PROJECT_DB_USER_VERSION:
                if _ensure_missing_schema_columns(conn):
                    conn.commit()
                _mark_db_initialized(db_path)
                return conn
            conn.execute("PRAGMA journal_mode = WAL;")
        conn.executescript(PROJECT_SCHEMA_SQL); _ensure_v11_schema(conn)
        conn.execute(f"PRAGMA user_version = {_PROJECT_DB_USER_VERSION};"); conn.execute("PRAGMA foreign_keys = ON;"); conn.commit()
        _mark_db_initialized(db_path); return conn
    except Exception: conn.close(); raise

def _build_schema_hint(conn: sqlite3.Connection, sql: str, err_msg: str) -> str:
    low = err_msg.lower()
    if "no such table" not in low and "no such column" not in low:
        return ""
    try:
        tables = [str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name;").fetchall()]
        if "no such table" in low:
            return f" | Tabelas disponíveis: {', '.join(tables)}" if tables else ""
        table_by_lower = {t.lower(): t for t in tables}
        matched: list[str] = []
        seen: set[str] = set()
        for tok in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", sql):
            canon = table_by_lower.get(tok.lower())
            if canon is not None and canon not in seen:
                seen.add(canon)
                matched.append(canon)
                if len(matched) >= 4:
                    break
        parts: list[str] = []
        for tbl in matched:
            safe_tbl = tbl.replace('"', '""')
            cols = [str(r[1]) for r in conn.execute(f'PRAGMA table_info("{safe_tbl}");').fetchall()]
            if cols:
                parts.append(f"{tbl}({', '.join(cols)})")
        if parts:
            return f" | Colunas: {'; '.join(parts)}"
        return f" | Tabelas disponíveis: {', '.join(tables)}" if tables else ""
    except sqlite3.Error as hint_exc:
        _LOGGER.debug("Falha ao inspecionar schema para dica de erro SQL: %s", hint_exc)
        return ""


class ProjectDbCoreAdapter:
    """Adaptador central de armazenamento SQLite WAL + dump SQL determinístico por workspace."""

    @staticmethod
    def project_db_path(workspace: str | Path, *, prefer_canonical: bool = False) -> Path: return _resolve_root(workspace, prefer_canonical=prefer_canonical) / ".agents" / "project.db"
    @staticmethod
    def project_sql_path(workspace: str | Path, *, prefer_canonical: bool = False) -> Path: return _resolve_root(workspace, prefer_canonical=prefer_canonical) / ".agents" / "project.sql"
    @staticmethod
    def is_sql_export_deferred(workspace: str | Path) -> bool: return is_secondary_git_worktree(workspace)
    @classmethod
    def has_project_store(cls, workspace: str | Path) -> bool:
        agents_dir = _resolve_root(workspace) / ".agents"
        return (agents_dir / "project.db").is_file() or (agents_dir / "project.sql").is_file()
    @classmethod
    def ensure_db(cls, workspace: str | Path, *, force_rebuild_from_sql: bool = False, prefer_canonical: bool = False) -> Path:
        agents_dir = _resolve_root(workspace, prefer_canonical=prefer_canonical) / ".agents"
        db_path, sql_path = agents_dir / "project.db", agents_dir / "project.sql"
        if not ensure_schema_synced_with_repair(db_path, sql_path, _PROJECT_DB_USER_VERSION, force=force_rebuild_from_sql, rebuild_fn=_rebuild_db_unlocked, check_sql_mtime=True) and not _is_db_initialized(db_path):
            _open_initialized_rw(db_path).close()
        return db_path
    @classmethod
    def connect_rw(cls, workspace: str | Path) -> sqlite3.Connection:
        agents_dir = _resolve_root(workspace) / ".agents"
        db_path, sql_path = agents_dir / "project.db", agents_dir / "project.sql"
        if ensure_schema_synced_with_repair(db_path, sql_path, _PROJECT_DB_USER_VERSION, rebuild_fn=_rebuild_db_unlocked, check_sql_mtime=True):
            conn = sqlite3.connect(str(db_path))
            try: conn = _configure_rw_connection(conn)
            except Exception: conn.close(); raise
        else:
            conn = _open_initialized_rw(db_path)
        if cls.is_sql_export_deferred(workspace):
            try: mark_deferred_sql_pending(db_path)
            except Exception: conn.close(); raise
        return conn
    @classmethod
    def connect_ro(cls, workspace: str | Path) -> sqlite3.Connection:
        agents_dir = _resolve_root(workspace) / ".agents"
        db_path, sql_path = agents_dir / "project.db", agents_dir / "project.sql"
        if db_path.is_file() and (has_deferred_sql_pending(db_path) or not _sql_is_newer(db_path, sql_path)):
            if not is_db_divergent_from_sql(db_path, sql_path, _PROJECT_DB_USER_VERSION): return _open_file_ro(db_path)
        else:
            assert_no_schema_downgrade(db_path, sql_path, _PROJECT_DB_USER_VERSION)
        return _open_memory_ro(sql_path if sql_path.is_file() else None)
    @classmethod
    def execute_readonly_query(cls, workspace: str | Path, sql: str, params: list[Any] | tuple[Any, ...] = (), limit: int = 200) -> dict[str, Any]:
        is_valid, result_or_err = validate_readonly_sql(sql)
        if not is_valid: raise ValueError(result_or_err)
        if isinstance(limit, bool) or not isinstance(limit, (int, str)): raise ValueError("limit inválido")
        try: raw_limit = limit if isinstance(limit, int) else int(limit.strip())
        except (TypeError, ValueError, OverflowError) as exc: raise ValueError("limit inválido") from exc
        bounded_limit = max(1, min(raw_limit, 1000))
        try:
            with closing(cls.connect_ro(workspace)) as conn:
                try:
                    cursor = conn.execute(result_or_err, tuple(params))
                    columns, fetched = [desc[0] for desc in (cursor.description or ())], cursor.fetchmany(bounded_limit + 1)
                except sqlite3.Error as exc:
                    hint = _build_schema_hint(conn, result_or_err, str(exc))
                    raise ValueError(f"Erro SQL: {exc}{hint}") from exc
        except sqlite3.Error as exc: raise ValueError(f"Erro SQL: {exc}") from exc
        rows = [dict(zip(columns, tuple(row))) for row in fetched[:bounded_limit]]
        return {"ok": True, "columns": columns, "rows": rows, "row_count": len(rows), "truncated": len(fetched) > bounded_limit}
    @classmethod
    def export_deterministic_sql(cls, workspace: str | Path, *, conn: sqlite3.Connection | None = None) -> Path:
        agents_dir = _resolve_root(workspace) / ".agents"
        db_path, sql_path = agents_dir / "project.db", agents_dir / "project.sql"
        if conn is None:
            if not ensure_schema_synced_with_repair(db_path, sql_path, _PROJECT_DB_USER_VERSION, rebuild_fn=_rebuild_db_unlocked, check_sql_mtime=True) and not _is_db_initialized(db_path):
                _open_initialized_rw(db_path).close()
        if cls.is_sql_export_deferred(workspace):
            active = conn if conn is not None else _open_file_ro(db_path)
            try:
                assert_no_schema_downgrade(db_path, sql_path, _PROJECT_DB_USER_VERSION, conn=active)
                _mark_db_initialized(db_path)
                with _project_store_lock(sql_path.parent):
                    mark_deferred_sql_pending(db_path)
            finally:
                if conn is None: active.close()
            return sql_path
        with _project_store_lock(sql_path.parent):
            lines = [f"-- agent-engineering-suite project store (schema_version={PROJECT_SCHEMA_VERSION}, user_version={_PROJECT_DB_USER_VERSION})", "BEGIN TRANSACTION;"]
            active = conn if conn is not None else _open_file_ro(db_path)
            started_tx = False
            try:
                assert_no_schema_downgrade(db_path, sql_path, _PROJECT_DB_USER_VERSION, conn=active)
                _mark_db_initialized(db_path)
                if not active.in_transaction: active.execute("BEGIN DEFERRED;"); started_tx = True
                for table, columns, order_by_sql in DUMP_TABLE_ORDER:
                    cols_sql = ", ".join(columns)
                    for row in active.execute(f"SELECT {cols_sql} FROM {table} ORDER BY {order_by_sql};"):
                        lines.append(f"INSERT INTO {table} ({cols_sql}) VALUES ({', '.join(_sql_literal(row[c]) for c in columns)});")
            finally:
                if started_tx and active.in_transaction: active.execute("ROLLBACK;")
                if conn is None: active.close()
            payload, sql_key = "\n".join([*lines, "COMMIT;"]) + "\n", os.path.normcase(os.path.abspath(str(sql_path)))
            if sql_path.is_file():
                st_sql, cached = sql_path.stat(), _LAST_SQL_EXPORT.get(sql_key)
                same = (cached[2] == payload) if (cached and cached[0] == st_sql.st_size and cached[1] == st_sql.st_mtime_ns) else (sql_path.read_text(encoding="utf-8") == payload)
                if same:
                    if st_sql.st_mtime > (db_mtime := db_path.stat().st_mtime):
                        os.utime(sql_path, (db_mtime, db_mtime)); st_sql = sql_path.stat()
                    _remember_sql_export(sql_key, (st_sql.st_size, st_sql.st_mtime_ns, payload))
                    if has_deferred_sql_pending(db_path) or read_applied_sql_sha256(db_path) != compute_sql_sha256(sql_path):
                        record_applied_sql_sha256(db_path, sql_path)
                    return sql_path
            _write_sql_payload(sql_path, payload)
            if sql_path.stat().st_mtime > (db_mtime := db_path.stat().st_mtime): os.utime(sql_path, (db_mtime, db_mtime))
            st_new = sql_path.stat()
            _remember_sql_export(sql_key, (st_new.st_size, st_new.st_mtime_ns, payload)); record_applied_sql_sha256(db_path, sql_path)
            return sql_path
    @classmethod
    def mark_initialized(cls, workspace: str | Path) -> None: _mark_db_initialized(cls.project_db_path(workspace))
    @classmethod
    def check_integrity(cls, workspace: str | Path) -> dict[str, Any]:
        with closing(cls.connect_ro(workspace)) as conn:
            integrity_rows = [str(r[0]) for r in conn.execute("PRAGMA integrity_check;").fetchall()]
            fk_rows = [dict(r) for r in conn.execute("PRAGMA foreign_key_check;").fetchall()]
        return {"ok": integrity_rows == ["ok"] and not fk_rows, "integrity_check": integrity_rows, "foreign_key_check": fk_rows}

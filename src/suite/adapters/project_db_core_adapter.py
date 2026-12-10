# Role: adapter
"""Adaptador SQLite WAL + dump determinístico .agents/project.sql para estado estruturado de projeto."""

from __future__ import annotations

import logging, math, os, sqlite3, tempfile, time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

from suite.policies.project_schema_ddl import DUMP_TABLE_ORDER, PROJECT_SCHEMA_SQL, PROJECT_SCHEMA_VERSION
from suite.policies.project_sql_policy import validate_readonly_sql

_LOGGER = logging.getLogger(__name__)
_MTIME_EPSILON_SEC = 0.01
_LOCK_STALE_SEC, _LOCK_TIMEOUT_SEC, _LOCK_POLL_SEC = 30.0, 5.0, 0.02
_REPLACE_ATTEMPTS, _REPLACE_BACKOFF_SEC = 5, 0.02
_INITIALIZED_PROJECT_DBS: set[tuple[str, int, int, int]] = set()

def _resolve_root(workspace: str | Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(workspace))))

def _db_stat_key(db_path: Path) -> tuple[str, int, int, int]:
    st = db_path.stat()
    return (str(db_path.resolve(strict=False)), st.st_ino, st.st_size, st.st_mtime_ns)

def _unlink_best_effort(target: Path) -> None:
    try:
        target.unlink(missing_ok=True)
    except OSError as exc:
        _LOGGER.debug("Falha transitória ao remover '%s': %s", target.name, exc)

def _remove_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        _unlink_best_effort(Path(f"{db_path}{suffix}"))

def _replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_BACKOFF_SEC)

@contextmanager
def _project_store_lock(store_dir: Path) -> Iterator[None]:
    """Serializa rebuild e exportação via lock exclusivo com limpeza de lock órfão."""
    store_dir.mkdir(parents=True, exist_ok=True)
    if os.environ.get("SUITE_DATA_DIR"):
        yield
        return
    lock_path, deadline = store_dir / ".project_db.lock", time.monotonic() + _LOCK_TIMEOUT_SEC
    while True:
        try:
            os.close(os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR))
            break
        except FileExistsError:
            try:
                if lock_path.is_file() and (time.time() - lock_path.stat().st_mtime) > _LOCK_STALE_SEC:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError as exc:
                _LOGGER.debug("Lock '%s' alterado durante checagem de órfão: %s", lock_path.name, exc)
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Tempo esgotado aguardando lock '{lock_path.name}'.")
            time.sleep(_LOCK_POLL_SEC)
    try:
        yield
    finally:
        _unlink_best_effort(lock_path)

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
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn

def _configure_rw_connection(conn: sqlite3.Connection, *, init_wal: bool = False) -> sqlite3.Connection:
    conn.row_factory = sqlite3.Row
    if init_wal:
        conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = OFF;" if os.environ.get("SUITE_DATA_DIR") else "PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn

def _load_schema_and_sql(conn: sqlite3.Connection, sql_path: Path | None, label: str) -> None:
    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.executescript(PROJECT_SCHEMA_SQL)
    if sql_path is not None and sql_path.is_file():
        sql_body = sql_path.read_text(encoding="utf-8")
        if sql_body.strip():
            conn.executescript(sql_body)
    conn.execute("PRAGMA foreign_keys = ON;")
    fk_issues = conn.execute("PRAGMA foreign_key_check;").fetchall()
    if fk_issues:
        raise sqlite3.IntegrityError(f"Violações de chave estrangeira ao carregar '{label}': {len(fk_issues)}")

def _open_memory_ro(sql_path: Path | None) -> sqlite3.Connection:
    """Carrega esquema e opcionalmente project.sql em :memory: sem escrever no workspace."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        _load_schema_and_sql(conn, sql_path, sql_path.name if sql_path else ":memory:")
        conn.execute("PRAGMA query_only = ON;")
        return conn
    except Exception:
        conn.close()
        raise

def _rebuild_db_atomically(db_path: Path, sql_path: Path) -> None:
    """Reconstrói .agents/project.db atomicamente a partir de PROJECT_SCHEMA_SQL + project.sql."""
    with _project_store_lock(db_path.parent):
        fd, tmp_name = tempfile.mkstemp(prefix=".project_rebuild_", suffix=".db", dir=str(db_path.parent))
        os.close(fd)
        tmp_path, replaced = Path(tmp_name), False
        try:
            with closing(sqlite3.connect(str(tmp_path))) as conn:
                _load_schema_and_sql(conn, sql_path, db_path.name)
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.commit()
            _remove_sidecars(tmp_path)
            _replace_with_retry(tmp_path, db_path)
            replaced = True
            _remove_sidecars(db_path)
            if db_path.is_file():
                _INITIALIZED_PROJECT_DBS.add(_db_stat_key(db_path))
        finally:
            if not replaced:
                _remove_sidecars(tmp_path)
                _unlink_best_effort(tmp_path)

def _init_fresh_db(db_path: Path) -> None:
    if db_path.is_file() and _db_stat_key(db_path) in _INITIALIZED_PROJECT_DBS:
        return
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _configure_rw_connection(conn, init_wal=True)
        conn.executescript(PROJECT_SCHEMA_SQL)
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.commit()
    if db_path.is_file():
        _INITIALIZED_PROJECT_DBS.add(_db_stat_key(db_path))

def _sql_is_newer(db_path: Path, sql_path: Path) -> bool:
    return sql_path.is_file() and (not db_path.is_file() or sql_path.stat().st_mtime > db_path.stat().st_mtime + _MTIME_EPSILON_SEC)

class ProjectDbCoreAdapter:
    """Adaptador central de armazenamento SQLite WAL + dump SQL determinístico por workspace."""

    @staticmethod
    def project_db_path(workspace: str | Path) -> Path: return _resolve_root(workspace) / ".agents" / "project.db"
    @staticmethod
    def project_sql_path(workspace: str | Path) -> Path: return _resolve_root(workspace) / ".agents" / "project.sql"
    @classmethod
    def has_project_store(cls, workspace: str | Path) -> bool:
        return cls.project_db_path(workspace).is_file() or cls.project_sql_path(workspace).is_file()
    @classmethod
    def ensure_db(cls, workspace: str | Path, *, force_rebuild_from_sql: bool = False) -> Path:
        db_path, sql_path = cls.project_db_path(workspace), cls.project_sql_path(workspace)
        if sql_path.is_file() and (force_rebuild_from_sql or _sql_is_newer(db_path, sql_path)):
            _rebuild_db_atomically(db_path, sql_path)
        else:
            _init_fresh_db(db_path)
        return db_path
    @classmethod
    def connect_rw(cls, workspace: str | Path) -> sqlite3.Connection:
        return _configure_rw_connection(sqlite3.connect(str(cls.ensure_db(workspace))))
    @classmethod
    def connect_ro(cls, workspace: str | Path) -> sqlite3.Connection:
        db_path, sql_path = cls.project_db_path(workspace), cls.project_sql_path(workspace)
        if db_path.is_file() and not _sql_is_newer(db_path, sql_path):
            return _open_file_ro(db_path)
        return _open_memory_ro(sql_path if sql_path.is_file() else None)
    @classmethod
    def execute_readonly_query(
        cls, workspace: str | Path, sql: str, params: list[Any] | tuple[Any, ...] = (), limit: int = 200
    ) -> dict[str, Any]:
        is_valid, result_or_err = validate_readonly_sql(sql)
        if not is_valid:
            raise ValueError(result_or_err)
        if isinstance(limit, bool):
            raise ValueError("limit inválido")
        try:
            bounded_limit = max(1, min(int(limit), 1000))
        except (TypeError, ValueError) as exc:
            raise ValueError("limit inválido") from exc
        try:
            with closing(cls.connect_ro(workspace)) as conn:
                cursor = conn.execute(result_or_err, tuple(params))
                columns = [desc[0] for desc in (cursor.description or ())]
                fetched = cursor.fetchmany(bounded_limit + 1)
        except sqlite3.Error as exc:
            raise ValueError(f"Erro SQL: {exc}") from exc
        rows = [dict(zip(columns, tuple(row))) for row in fetched[:bounded_limit]]
        return {"ok": True, "columns": columns, "rows": rows, "row_count": len(rows), "truncated": len(fetched) > bounded_limit}
    @classmethod
    def export_deterministic_sql(cls, workspace: str | Path) -> Path:
        db_path, sql_path = cls.ensure_db(workspace), cls.project_sql_path(workspace)
        with _project_store_lock(sql_path.parent):
            lines = [f"-- agent-engineering-suite project store (schema_version={PROJECT_SCHEMA_VERSION})", "BEGIN TRANSACTION;"]
            with closing(_open_file_ro(db_path)) as conn:
                for table, columns, order_by_sql in DUMP_TABLE_ORDER:
                    cols_sql = ", ".join(columns)
                    for row in conn.execute(f"SELECT {cols_sql} FROM {table} ORDER BY {order_by_sql};"):
                        lines.append(f"INSERT INTO {table} ({cols_sql}) VALUES ({', '.join(_sql_literal(row[c]) for c in columns)});")
            payload = "\n".join([*lines, "COMMIT;"]) + "\n"
            if sql_path.is_file() and sql_path.read_text(encoding="utf-8") == payload:
                return sql_path
            if os.environ.get("SUITE_DATA_DIR"):
                with sql_path.open("w", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload)
            else:
                fd, tmp_name = tempfile.mkstemp(prefix=".project_dump_", suffix=".sql", dir=str(sql_path.parent))
                os.close(fd)
                tmp_path = Path(tmp_name)
                try:
                    with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
                        handle.write(payload)
                    _replace_with_retry(tmp_path, sql_path)
                finally:
                    _unlink_best_effort(tmp_path)
            if sql_path.stat().st_mtime > (db_mtime := db_path.stat().st_mtime):
                os.utime(sql_path, (db_mtime, db_mtime))
            return sql_path
    @classmethod
    def check_integrity(cls, workspace: str | Path) -> dict[str, Any]:
        with closing(cls.connect_ro(workspace)) as conn:
            integrity_rows = [str(r[0]) for r in conn.execute("PRAGMA integrity_check;").fetchall()]
            fk_rows = [dict(r) for r in conn.execute("PRAGMA foreign_key_check;").fetchall()]
        return {"ok": integrity_rows == ["ok"] and not fk_rows, "integrity_check": integrity_rows, "foreign_key_check": fk_rows}

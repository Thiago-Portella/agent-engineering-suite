# Role: adapter
"""Adaptador SQLite WAL para flags efêmeros de sessão e detecção segura de workspace de projeto."""

import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.presence_store_adapter import PRESENCE_SCHEMA_VERSION, PresenceStoreAdapter
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.policies.session_bundle_policy import SAFE_SESSION_ID_RE, validate_session_id

_DbStatKey = tuple[str, int, int, int, int]
_INITIALIZED_FLAG_DBS: set[_DbStatKey] = set()


def _flag_db_stat_key(db_path: Path) -> _DbStatKey | None:
    try:
        st = db_path.stat()
    except OSError as exc:
        append_diagnostic_log("session_runtime_state", f"Falha transitória ao inspecionar '{db_path.name}': {exc}")
        return None
    if st.st_ino == 0:
        return None
    return (str(db_path.resolve(strict=False)), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
_FLAG_COLUMNS: tuple[str, ...] = (
    "explicit_orchestrator",
    "has_spawned_subagent",
    "has_direct_edit",
    "mvi_guard_prompted",
    "session_manifest_initialized",
)
_VALID_FLAG_COLUMNS: frozenset[str] = frozenset(_FLAG_COLUMNS)
_PROJECT_MANIFEST_FILES: tuple[str, ...] = ("pyproject.toml", "package.json", "Cargo.toml", "go.mod")
_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("explicit_orchestrator", "INTEGER NOT NULL DEFAULT 0"),
    ("has_spawned_subagent", "INTEGER NOT NULL DEFAULT 0"),
    ("has_direct_edit", "INTEGER NOT NULL DEFAULT 0"),
    ("mvi_guard_prompted", "INTEGER NOT NULL DEFAULT 0"),
    ("session_manifest_initialized", "INTEGER NOT NULL DEFAULT 0"),
    ("updated_at", "REAL NOT NULL DEFAULT 0.0"),
)
_SELECT_FLAGS_SQL = (
    "SELECT explicit_orchestrator, has_spawned_subagent, has_direct_edit, "
    "mvi_guard_prompted, session_manifest_initialized "
    "FROM session_runtime_flags WHERE root_session_id = ?"
)
_UPSERT_FLAGS_SQL = (
    "INSERT INTO session_runtime_flags ("
    "root_session_id, explicit_orchestrator, has_spawned_subagent, "
    "has_direct_edit, mvi_guard_prompted, session_manifest_initialized, updated_at"
    ") VALUES (?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(root_session_id) DO UPDATE SET "
    "explicit_orchestrator = excluded.explicit_orchestrator, "
    "has_spawned_subagent = excluded.has_spawned_subagent, "
    "has_direct_edit = excluded.has_direct_edit, "
    "mvi_guard_prompted = excluded.mvi_guard_prompted, "
    "session_manifest_initialized = excluded.session_manifest_initialized, "
    "updated_at = excluded.updated_at"
)
FLAGS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS session_runtime_flags (
    root_session_id TEXT PRIMARY KEY,
    explicit_orchestrator INTEGER NOT NULL DEFAULT 0,
    has_spawned_subagent INTEGER NOT NULL DEFAULT 0,
    has_direct_edit INTEGER NOT NULL DEFAULT 0,
    mvi_guard_prompted INTEGER NOT NULL DEFAULT 0,
    session_manifest_initialized INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0.0
);
"""


def _default_flags() -> dict[str, bool]:
    return {col: False for col in _FLAG_COLUMNS}


def _row_to_flags(row: sqlite3.Row | None) -> dict[str, bool]:
    return _default_flags() if row is None else {col: bool(row[col]) for col in _FLAG_COLUMNS}


def is_valid_session_identifier(session_id: str) -> bool:
    """Valida previamente um session_id sem lançar exceção para controle de fluxo."""
    cleaned = str(session_id or "").strip()
    return bool(
        cleaned
        and ".." not in cleaned
        and "/" not in cleaned
        and "\\" not in cleaned
        and SAFE_SESSION_ID_RE.match(cleaned)
    )


class SessionRuntimeStateAdapter:
    """Persiste atomicamente flags de execução por árvore de sessão em presence_mesh.db."""

    def __init__(self, store: PresenceStoreAdapter | None = None) -> None:
        self.store = store or PresenceStoreAdapter()
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        db_path = self.store.db_path
        if db_path.is_file() and (key := _flag_db_stat_key(db_path)) is not None and key in _INITIALIZED_FLAG_DBS:
            return
        with closing(self.store.connect()) as conn:
            ver_row = conn.execute("PRAGMA user_version;").fetchone()
            if ver_row is None or int(ver_row[0]) < PRESENCE_SCHEMA_VERSION:
                conn.executescript(FLAGS_SCHEMA_SQL)
                existing = {str(r["name"]) for r in conn.execute("PRAGMA table_info(session_runtime_flags)").fetchall()}
                for col_name, col_def in _MIGRATION_COLUMNS:
                    if col_name not in existing:
                        conn.execute(f"ALTER TABLE session_runtime_flags ADD COLUMN {col_name} {col_def}")
                conn.commit()
        if db_path.is_file() and (key := _flag_db_stat_key(db_path)) is not None:
            if len(_INITIALIZED_FLAG_DBS) >= 256:
                _INITIALIZED_FLAG_DBS.clear()
            _INITIALIZED_FLAG_DBS.add(key)

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        with closing(self.store.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def get_flags(self, root_session_id: str) -> dict[str, bool]:
        """Retorna os cinco flags booleanos persistidos para a sessão raiz."""
        root_id = str(root_session_id or "default")
        try:
            with closing(self.store.connect()) as conn:
                row = conn.execute(_SELECT_FLAGS_SQL, (root_id,)).fetchone()
            return _row_to_flags(row)
        except sqlite3.Error as exc:
            append_diagnostic_log("session_runtime_state", f"Falha ao ler flags de '{root_id}': {exc}")
            return _default_flags()

    def update_flags(self, root_session_id: str, **updates: bool) -> dict[str, bool]:
        """Atualiza atomicamente os flags informados e devolve o estado consolidado."""
        root_id = str(root_session_id or "default")
        unknown = [key for key in updates if key not in _VALID_FLAG_COLUMNS]
        if unknown:
            raise ValueError(f"Flags de sessão desconhecidos: {unknown}")
        now_ts = time.time()
        try:
            with self._immediate_tx() as conn:
                current = _row_to_flags(conn.execute(_SELECT_FLAGS_SQL, (root_id,)).fetchone())
                for key, val in updates.items():
                    current[key] = bool(val)
                conn.execute(
                    _UPSERT_FLAGS_SQL,
                    (root_id, *(int(current[col]) for col in _FLAG_COLUMNS), now_ts),
                )
            return current
        except sqlite3.Error as exc:
            append_diagnostic_log("session_runtime_state", f"Falha ao gravar flags de '{root_id}': {exc}")
            return _default_flags()


def _has_project_manifest(ws_root: Path) -> bool:
    return any((not (ws_root / f).is_symlink()) and (ws_root / f).is_file() for f in _PROJECT_MANIFEST_FILES)


def detect_real_project_workspace(workspace_paths: list[str]) -> tuple[str, bool]:
    """Retorna (workspace_dir, is_git_repo) do primeiro diretório de projeto real encontrado."""
    for raw_ws in workspace_paths:
        cleaned = str(raw_ws or "").strip()
        if not cleaned:
            continue
        ws_root = Path(cleaned)
        if ws_root.is_symlink() or not ws_root.is_dir():
            continue
        git_marker = ws_root / ".git"
        # Em worktrees Git, .git é um arquivo apontando para o gitdir principal.
        is_git_repo = (not git_marker.is_symlink()) and (git_marker.is_dir() or git_marker.is_file())
        if is_git_repo or _has_project_manifest(ws_root):
            return str(ws_root.resolve()), is_git_repo
    return "", False


def has_uncommitted_git_changes(workspace: str, runner: Callable[..., Any] = run_silent) -> bool:
    """Retorna True se o repositório Git possuir alterações pendentes no working tree."""
    cleaned = str(workspace or "").strip()
    if not cleaned:
        return False
    ws_root = Path(cleaned)
    if ws_root.is_symlink() or not ws_root.is_dir():
        return False
    try:
        proc = runner(["git", "status", "--porcelain"], cwd=str(ws_root), timeout=5.0)
        return int(getattr(proc, "returncode", 1)) == 0 and bool(str(getattr(proc, "stdout", "") or "").strip())
    except OSError as exc:
        append_diagnostic_log("session_runtime_state", f"Falha ao verificar git status em '{cleaned}': {exc}")
        return False


def session_manifest_exists(workspace: str, session_id: str) -> bool:
    """Verifica com proteção anti-traversal e anti-symlink se .tmp/sessions/<id>/.manifest.json existe."""
    if not is_valid_session_identifier(session_id):
        return False
    safe_id = validate_session_id(session_id)
    ws_root = Path(workspace)
    if ws_root.is_symlink() or not ws_root.is_dir():
        return False
    resolved_ws = ws_root.resolve()
    tmp_root = resolved_ws / ".tmp"
    sessions_root = tmp_root / "sessions"
    session_dir = sessions_root / safe_id
    manifest_path = session_dir / ".manifest.json"
    for node, boundary in (
        (tmp_root, resolved_ws),
        (sessions_root, tmp_root),
        (session_dir, sessions_root),
        (manifest_path, session_dir),
    ):
        if node.is_symlink():
            return False
        try:
            if not node.resolve().is_relative_to(boundary.resolve()):
                return False
        except OSError as exc:
            append_diagnostic_log("session_runtime_state", f"Falha ao resolver caminho seguro '{node}': {exc}")
            return False
    return manifest_path.is_file()


def to_workspace_relative_posix(workspace: str, file_path: str) -> str:
    """Converte file_path para caminho POSIX relativo ao workspace ou retorna '' se externo/inválido."""
    raw = str(file_path or "").strip()
    if not raw or not workspace:
        return ""
    try:
        ws_root = Path(workspace).resolve()
        candidate = Path(raw)
        resolved = candidate.resolve(strict=False) if candidate.is_absolute() else (ws_root / candidate).resolve(strict=False)
        if not resolved.is_relative_to(ws_root):
            return ""
        rel = resolved.relative_to(ws_root).as_posix()
        return "" if rel in {"", "."} else rel
    except (OSError, ValueError) as exc:
        append_diagnostic_log("session_runtime_state", f"Falha ao relativizar '{raw}' em '{workspace}': {exc}")
        return ""

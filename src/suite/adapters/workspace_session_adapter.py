# Role: adapter
"""Adaptador de I/O seguro para contexto MVI, session bundles (.tmp/sessions/) e saúde SQLite."""

import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import presence_db_path
from suite.policies.session_bundle_policy import validate_session_id

IGNORED_WALK_DIRS = frozenset(
    {".git", ".tmp", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
)


def _assert_safe_within(path: Path, boundary: Path, label: str) -> Path:
    """Rejeita symlinks e qualquer caminho resolvido fora da fronteira permitida."""
    if path.is_symlink():
        raise ValueError(f"Symlink não permitido em '{label}': {path.name!r}")
    resolved_path = path.resolve()
    resolved_boundary = boundary.resolve()
    if not resolved_path.is_relative_to(resolved_boundary):
        raise ValueError(f"Caminho fora da fronteira permitida em '{label}': {path.name!r}")
    return resolved_path


def _is_within_boundary(path: Path, boundary: Path) -> bool:
    return not path.is_symlink() and path.resolve().is_relative_to(boundary.resolve())


def _resolve_session_dir(workspace: str, session_id: str) -> Path:
    safe_id = validate_session_id(session_id)
    ws_root = Path(workspace).resolve()
    tmp_root = _assert_safe_within(ws_root / ".tmp", ws_root, ".tmp")
    sessions_root = _assert_safe_within(tmp_root / "sessions", tmp_root, ".tmp/sessions")
    session_dir = _assert_safe_within(sessions_root / safe_id, sessions_root, f"session:{safe_id}")
    if session_dir == sessions_root:
        raise ValueError(f"Caminho de sessão inválido fora da fronteira: {session_id!r}")
    return session_dir


def is_existing_workspace_dir(workspace: str) -> bool:
    """Verifica em O(1) se o caminho informado corresponde a um diretório existente sem symlink."""
    ws_root = Path(workspace)
    return not ws_root.is_symlink() and ws_root.is_dir()


def has_project_db_store(workspace: str) -> bool:
    """Checagem O(1) indicando se o workspace possui .agents/project.db ou .agents/project.sql."""
    ws_root = Path(workspace)
    if not ws_root.is_dir():
        return False
    agents_dir = ws_root / ".agents"
    if agents_dir.is_symlink() or not agents_dir.is_dir():
        return False
    for fname in ("project.db", "project.sql"):
        candidate = agents_dir / fname
        if not candidate.is_symlink() and candidate.is_file():
            return True
    return False


def has_mvi_context_dir(workspace: str) -> bool:
    """Checagem O(1) indicando presença de .agents/project.db|.sql (SQLite-first) ou MVI legado."""
    ws_root = Path(workspace)
    if not ws_root.is_dir():
        return False
    if has_project_db_store(workspace):
        return True
    ctx_dir = ws_root / ".agents" / "context"
    if not ctx_dir.is_symlink() and ctx_dir.is_dir():
        return True
    oac_file = ws_root / ".oac.json"
    return not oac_file.is_symlink() and oac_file.is_file()


def collect_mvi_workspace(workspace: str) -> tuple[bool, dict[str, str], set[str]]:
    """Coleta arquivos .md em .agents/context/ e todos os caminhos POSIX existentes do workspace."""
    ws_root = Path(workspace).resolve()
    agents_dir = ws_root / ".agents"
    ctx_dir = agents_dir / "context"
    if (
        not ws_root.is_dir()
        or agents_dir.is_symlink()
        or ctx_dir.is_symlink()
        or not ctx_dir.is_dir()
        or not _is_within_boundary(ctx_dir, ws_root)
    ):
        return False, {}, set()

    context_files: dict[str, str] = {}
    for root, dirs, files in os.walk(ctx_dir, followlinks=False):
        root_path = Path(root)
        dirs[:] = sorted(d for d in dirs if _is_within_boundary(root_path / d, ctx_dir))
        for fname in sorted(files):
            if not fname.lower().endswith(".md"):
                continue
            fpath = root_path / fname
            if not _is_within_boundary(fpath, ctx_dir):
                continue
            rel = fpath.relative_to(ws_root).as_posix()
            context_files[rel] = fpath.read_text(encoding="utf-8", errors="replace")

    existing_paths: set[str] = set()
    for root, dirs, files in os.walk(ws_root, followlinks=False):
        root_path = Path(root)
        dirs[:] = sorted(
            d for d in dirs if d not in IGNORED_WALK_DIRS and _is_within_boundary(root_path / d, ws_root)
        )
        for dname in dirs:
            existing_paths.add((root_path / dname).relative_to(ws_root).as_posix())
        for fname in sorted(files):
            fpath = root_path / fname
            if not _is_within_boundary(fpath, ws_root):
                continue
            existing_paths.add(fpath.relative_to(ws_root).as_posix())

    return True, context_files, existing_paths


def read_session_manifest(workspace: str, session_id: str) -> dict[str, Any]:
    """Lê o manifesto JSON de <workspace>/.tmp/sessions/<session_id>/.manifest.json com segurança."""
    session_dir = _resolve_session_dir(workspace, session_id)
    manifest_path = _assert_safe_within(session_dir / ".manifest.json", session_dir, ".manifest.json")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifesto de sessão não encontrado para '{session_id}'.")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Manifesto de sessão inválido para '{session_id}': esperado objeto JSON.")
    return data


def write_session_manifest(workspace: str, session_id: str, manifest: dict[str, Any]) -> Path:
    """Grava atomicamente .manifest.json dentro de <workspace>/.tmp/sessions/<session_id>/."""
    session_dir = _resolve_session_dir(workspace, session_id)
    session_dir.mkdir(parents=True, exist_ok=True)
    target = _assert_safe_within(session_dir / ".manifest.json", session_dir, ".manifest.json")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=session_dir,
            prefix=".manifest.json.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def collect_session_entries(workspace: str) -> tuple[list[dict[str, Any]], float]:
    """Coleta metadados de <workspace>/.tmp/sessions/* sem seguir symlinks externos."""
    ws_root = Path(workspace).resolve()
    now_ts = time.time()
    tmp_root = ws_root / ".tmp"
    sessions_dir = tmp_root / "sessions"
    entries: list[dict[str, Any]] = []
    if (
        not _is_within_boundary(tmp_root, ws_root)
        or not _is_within_boundary(sessions_dir, tmp_root)
        or not sessions_dir.is_dir()
    ):
        return entries, now_ts

    for item in sorted(sessions_dir.iterdir()):
        if not _is_within_boundary(item, sessions_dir) or not item.is_dir():
            continue
        manifest_path = item / ".manifest.json"
        status = "active"
        latest_mtime = os.lstat(item).st_mtime
        if not manifest_path.is_symlink() and manifest_path.is_file():
            latest_mtime = max(latest_mtime, os.lstat(manifest_path).st_mtime)
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    status = str(raw.get("status", "active")).strip().lower() or "active"
            except (OSError, ValueError):
                status = "active"
        entries.append(
            {
                "kind": "session",
                "session_id": item.name,
                "path": item.relative_to(ws_root).as_posix(),
                "status": status,
                "mtime": latest_mtime,
            }
        )
    return entries, now_ts


_INTEGRITY_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}


def check_presence_db_integrity() -> dict[str, Any]:
    """Executa PRAGMA integrity_check e foreign_key_check em presence_mesh.db sem falhar se ausente."""
    db_path = presence_db_path()
    if not db_path.is_file():
        return {"exists": False, "ok": True, "path": str(db_path), "integrity": "not_initialized", "foreign_key_errors": 0, "error": ""}
    st = db_path.stat()
    wal = Path(f"{db_path}-wal")
    wal_sig = wal.stat().st_mtime_ns if wal.is_file() else 0
    cache_key = (str(db_path.resolve(strict=False)), st.st_mtime_ns ^ wal_sig, st.st_size)
    if cache_key in _INTEGRITY_CACHE:
        return dict(_INTEGRITY_CACHE[cache_key])

    conn: sqlite3.Connection | None = None
    try:
        ro_uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=3.0)
        integrity_values = [str(row[0]) for row in conn.execute("PRAGMA integrity_check;").fetchall() if row]
        integrity_ok = len(integrity_values) == 1 and integrity_values[0].lower() == "ok"
        fk_errors = len(conn.execute("PRAGMA foreign_key_check;").fetchall())
        res = {
            "exists": True, "ok": integrity_ok and fk_errors == 0, "path": str(db_path),
            "integrity": integrity_values[0] if integrity_values else "empty",
            "foreign_key_errors": fk_errors, "error": "" if (integrity_ok and fk_errors == 0) else "integrity_or_foreign_key_failed",
        }
        _INTEGRITY_CACHE[cache_key] = res
        return dict(res)
    except (sqlite3.Error, OSError) as exc:
        return {"exists": True, "ok": False, "path": str(db_path), "integrity": f"error: {exc}", "foreign_key_errors": -1, "error": str(exc)}
    finally:
        if conn is not None:
            conn.close()

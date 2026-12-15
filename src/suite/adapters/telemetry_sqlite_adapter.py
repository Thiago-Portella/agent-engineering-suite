# Role: adapter
"""Adaptador seguro de filesystem e SQLite WAL para scan, migração, verify e registro de telemetria MCP."""

import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable, run_silent
from suite.policies.code_hygiene_policy import MAX_NEW_FILE_LINES
from suite.policies.telemetry_profile_policy import (
    REQUIRED_INDEXES,
    REQUIRED_TABLES,
    classify_software_profile,
)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")

TELEMETRY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS telemetry_sessions (
    session_id TEXT PRIMARY KEY, app_context_id TEXT NOT NULL DEFAULT 'default',
    runtime_mode TEXT NOT NULL DEFAULT 'STANDALONE', process_role TEXT NOT NULL DEFAULT 'STANDALONE',
    started_at_ms INTEGER NOT NULL, ended_at_ms INTEGER NOT NULL DEFAULT 0,
    has_bug_marker INTEGER NOT NULL DEFAULT 0, is_ephemeral INTEGER NOT NULL DEFAULT 0,
    is_pinned INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS telemetry_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES telemetry_sessions(session_id) ON DELETE CASCADE,
    timestamp_ms INTEGER NOT NULL, step_tick INTEGER NOT NULL, trace_id TEXT NOT NULL,
    category TEXT NOT NULL, source TEXT NOT NULL, context TEXT NOT NULL,
    tts_seq_index INTEGER NOT NULL DEFAULT 0, wall_clock_iso TEXT NOT NULL DEFAULT '',
    correlation_id TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telemetry_perf_samples (
    sample_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES telemetry_sessions(session_id) ON DELETE CASCADE,
    step_tick INTEGER NOT NULL, tick_ms REAL NOT NULL, max_tick_ms REAL NOT NULL DEFAULT 0.0,
    p95_tick_ms REAL NOT NULL DEFAULT 0.0, slow_queries_count INTEGER NOT NULL DEFAULT 0,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS telemetry_bug_snapshots (
    marker_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES telemetry_sessions(session_id) ON DELETE CASCADE,
    seq_ref INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL, state_snapshot_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS telemetry_mcp_commands (
    cmd_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES telemetry_sessions(session_id) ON DELETE CASCADE,
    trace_id TEXT NOT NULL, tool_name TEXT NOT NULL, request_json TEXT NOT NULL,
    response_json TEXT NOT NULL, latency_ms REAL NOT NULL DEFAULT 0.0, status TEXT NOT NULL DEFAULT 'OK'
);
CREATE INDEX IF NOT EXISTS idx_events_session_trace ON telemetry_events(session_id, trace_id);
CREATE INDEX IF NOT EXISTS idx_events_session_cat ON telemetry_events(session_id, category, seq);
CREATE INDEX IF NOT EXISTS idx_perf_session_tick ON telemetry_perf_samples(session_id, step_tick);
CREATE INDEX IF NOT EXISTS idx_bugs_session_seq ON telemetry_bug_snapshots(session_id, seq_ref);
"""


def _collect_project_signals(root: Path) -> dict[str, bool]:
    pkg = (root / "package.json").read_text(encoding="utf-8", errors="ignore").lower() if (root / "package.json").is_file() else ""
    pyp = (root / "pyproject.toml").read_text(encoding="utf-8", errors="ignore").lower() if (root / "pyproject.toml").is_file() else ""
    cargo = (root / "Cargo.toml").read_text(encoding="utf-8", errors="ignore").lower() if (root / "Cargo.toml").is_file() else ""
    return {
        "has_realtime_or_game": bool(list(root.glob("*.godot")) or "pygame" in pyp or "bevy" in cargo),
        "has_desktop_gui": any(t in pyp or t in pkg for t in ("wxpython", "pyside", "pyqt", "tkinter", "electron", "tauri")),
        "has_web_frontend": any(t in pkg for t in ("react", "vue", "svelte", "next", "astro", "vite")),
        "has_backend_api": any(t in pyp or t in pkg or t in cargo for t in ("fastapi", "flask", "django", "express", "nestjs", "axum")),
    }


def scan_project_telemetry(project_dir: Path | str) -> dict[str, Any]:
    """Inspeciona sinais de domínio, módulos candidatos e logs legados."""
    root = Path(project_dir).resolve()
    if not root.exists():
        return {"ok": False, "error": f"Diretório não encontrado: {root}"}
    profile = classify_software_profile(_collect_project_signals(root))
    candidates: list[dict[str, Any]] = []
    for ext in ("*.py", "*.ts", "*.js", "*.rs", "*.go", "*.cs"):
        for f in root.rglob(ext):
            if any(part in f.parts for part in ("node_modules", ".git", "build", "dist", "__pycache__", ".venv")):
                continue
            if any(k in f.name.lower() for k in ("telemetr", "flight", "logger", "observab")):
                lines = len(f.read_text(encoding="utf-8", errors="ignore").splitlines())
                candidates.append({"path": f.relative_to(root).as_posix(), "lines": lines, "needs_slicing": lines > MAX_NEW_FILE_LINES})
    logs_dir = root / "logs"
    jsonl_files = list(logs_dir.rglob("*.jsonl")) if logs_dir.is_dir() else []
    return {
        "ok": True,
        "project_root": str(root),
        "detected_profile": profile,
        "telemetry_modules": candidates,
        "legacy_jsonl_count": len(jsonl_files),
        "has_sqlite_telemetry_db": (logs_dir / "telemetry.db").is_file(),
        "has_dev_py": (root / "tools" / "dev.py").is_file(),
        "has_architecture_doc": (root / "docs" / "ARCHITECTURE.md").is_file(),
    }


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def migrate_legacy_jsonl(project_dir: Path | str, purge_legacy: bool = False) -> dict[str, Any]:
    """Importa logs .jsonl legados para logs/telemetry.db com fechamento garantido."""
    root = Path(project_dir).resolve()
    logs_dir = root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    db_path = logs_dir / "telemetry.db"
    jsonl_files = [f for f in sorted(logs_dir.rglob("*.jsonl")) if f.name != "latest_session.jsonl"]
    sessions_count = 0
    events_count = 0
    with closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.executescript(TELEMETRY_SCHEMA_SQL)
        with conn:
            for jf in jsonl_files:
                sid = jf.stem
                now_ms = int(time.time() * 1000)
                has_bug = 0
                conn.execute("INSERT OR IGNORE INTO telemetry_sessions(session_id, started_at_ms) VALUES(?, ?)", (sid, now_ms))
                for idx, raw_line in enumerate(jf.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError as exc:
                        append_diagnostic_log("telemetry", f"JSON inválido em {jf.name}:{idx}: {exc}")
                        continue
                    cat = str(obj.get("category", "EVENT"))
                    cur = conn.execute(
                        "INSERT INTO telemetry_events(session_id, timestamp_ms, step_tick, trace_id, category, source, context, payload) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                        (sid, _safe_int(obj.get("timestamp_ms"), now_ms), _safe_int(obj.get("step_tick", obj.get("sim_tick", 0))), str(obj.get("trace_id", f"trace_{idx:04d}")), cat, str(obj.get("source", "APP")), str(obj.get("context", "MAIN")), json.dumps(obj, ensure_ascii=False)),
                    )
                    events_count += 1
                    if cat == "USER_BUG_MARKER":
                        has_bug = 1
                        conn.execute(
                            "INSERT INTO telemetry_bug_snapshots(session_id, seq_ref, note, state_snapshot_json) VALUES(?, ?, ?, ?)",
                            (sid, cur.lastrowid, str(obj.get("summary", obj.get("note", "BUG_MARKER"))), json.dumps(obj.get("details", {}), ensure_ascii=False)),
                        )
                if has_bug:
                    conn.execute("UPDATE telemetry_sessions SET has_bug_marker=1 WHERE session_id=?", (sid,))
                sessions_count += 1
    if purge_legacy:
        for jf in jsonl_files:
            jf.unlink(missing_ok=True)
    return {"ok": True, "db_path": str(db_path), "imported_sessions": sessions_count, "imported_events": events_count}


def verify_telemetry_server(project_dir: Path | str, server_rel: str = "mcp/telemetry_server/server.py") -> dict[str, Any]:
    """Valida contenção de caminho, execução fora da raiz e integridade SQLite."""
    root = Path(project_dir).resolve()
    server_py = (root / server_rel).resolve()
    if not server_py.is_relative_to(root):
        return {"ok": False, "errors": ["Path traversal bloqueado em server_rel."]}
    errors: list[str] = []
    if not server_py.is_file():
        errors.append(f"Servidor MCP ausente: {server_py}")
    else:
        py_exe = resolve_real_python_executable(prefer_windowless=False)
        proc = run_silent(
            [py_exe, "-B", str(server_py)],
            input_text='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n',
            cwd=Path.home(),
            timeout=5.0,
        )
        if proc.returncode != 0:
            errors.append(f"Falha ao iniciar server.py fora da raiz: {proc.stderr.strip()}")
        for py_file in server_py.parent.glob("*.py"):
            lines = py_file.read_text(encoding="utf-8", errors="ignore").splitlines()
            if len(lines) > MAX_NEW_FILE_LINES:
                errors.append(f"{py_file.name} excede {MAX_NEW_FILE_LINES} linhas ({len(lines)}).")
            if not re.search(r"#\s*Role:\s*(entity|value|policy|port|adapter|service|controller)", "\n".join(lines[:5])):
                errors.append(f"{py_file.name} sem cabeçalho '# Role:' válido nas 5 primeiras linhas.")
    db_path = root / "logs" / "telemetry.db"
    if db_path.is_file():
        with closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn:
            conn.execute("PRAGMA foreign_keys=ON;")
            integ = conn.execute("PRAGMA integrity_check;").fetchall()
            fk_chk = conn.execute("PRAGMA foreign_key_check;").fetchall()
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        if integ != [("ok",)]:
            errors.append(f"Falha em PRAGMA integrity_check em telemetry.db: {integ}")
        if fk_chk != []:
            errors.append(f"Violação de chave estrangeira em telemetry.db: {fk_chk}")
        errors.extend(f"Tabela ausente em telemetry.db: {t}" for t in REQUIRED_TABLES if t not in tables)
        errors.extend(f"Índice ausente em telemetry.db: {idx}" for idx in REQUIRED_INDEXES if idx not in indexes)
    return {"ok": len(errors) == 0, "errors": errors}


def register_telemetry_plugin_bundle(
    name: str, display_name: str, server_path: str, description: str = "", base_plugins_dir: Path | str | None = None
) -> dict[str, Any]:
    """Empacota e registra com validação anti-path-traversal um servidor MCP local."""
    if not SLUG_RE.match(name):
        raise ValueError(f"Slug de plugin inválido: '{name}'. Use apenas [a-z0-9_-].")
    base_dir = (Path(base_plugins_dir) if base_plugins_dir else (Path.home() / ".gemini" / "config" / "plugins")).resolve()
    plugins_root = (base_dir / name).resolve()
    if not plugins_root.is_relative_to(base_dir):
        raise ValueError("Path traversal detectado no diretório de destino do plugin.")
    srv = Path(server_path).resolve()
    if not srv.is_file():
        raise ValueError(f"Arquivo de servidor MCP inexistente: {srv}")
    (plugins_root / "assets").mkdir(parents=True, exist_ok=True)
    desc = description or f"Servidor MCP integrado de telemetria e diagnóstico ({display_name})."
    manifest = {"name": name, "displayName": display_name, "version": "1.0.0", "description": desc, "logo": "assets/logo.svg"}
    mcp_cfg = {"mcpServers": {name: {"command": resolve_real_python_executable(), "args": ["-B", str(srv)]}}}
    logo_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128"><rect width="128" height="128" rx="24" fill="#0F172A"/></svg>\n'
    (plugins_root / "plugin.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (plugins_root / "mcp_config.json").write_text(json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (plugins_root / "README.md").write_text(f"# {display_name} (`{name}`)\n\n{desc}\n", encoding="utf-8")
    (plugins_root / "assets" / "logo.svg").write_text(logo_svg, encoding="utf-8")
    return {"ok": True, "plugin_dir": str(plugins_root), "server": str(srv)}

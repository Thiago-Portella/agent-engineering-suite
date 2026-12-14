# Role: adapter
"""Resolução de PLUGIN_ROOT e PLUGIN_DATA garantindo zero escrita dentro do clone Git."""

import os
import sys
import tempfile
import time
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parents[2]
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from suite import PLUGIN_NAME


_DEFAULT_PLUGIN_ROOT = Path(__file__).resolve().parents[3]
_ROOT_CACHE: dict[str, Path] = {}
_DATA_DIR_CACHE: dict[tuple[str, str, str], Path] = {}


def resolve_plugin_root() -> Path:
    """Resolve o diretório raiz do plugin."""
    env_root = os.environ.get("PLUGIN_ROOT", "").strip()
    if not env_root:
        return _DEFAULT_PLUGIN_ROOT
    cached = _ROOT_CACHE.get(env_root)
    if cached is not None:
        return cached
    resolved = Path(env_root).expanduser().resolve()
    _ROOT_CACHE[env_root] = resolved
    return resolved


def _is_inside_or_equal(candidate: Path, parent: Path) -> bool:
    cand_norm = os.path.normcase(str(candidate.resolve(strict=False)))
    parent_norm = os.path.normcase(str(parent.resolve(strict=False))).rstrip("\\/")
    return cand_norm == parent_norm or cand_norm.startswith(parent_norm + os.sep)


def resolve_plugin_data_dir() -> Path:
    """Resolve o diretório persistente externo para bancos, logs, estados e .venv."""
    env_suite = os.environ.get("SUITE_DATA_DIR", "").strip()
    env_pdata = os.environ.get("PLUGIN_DATA", "").strip()
    env_root = os.environ.get("PLUGIN_ROOT", "").strip()
    cache_key = (env_root, env_suite, env_pdata)
    cached = _DATA_DIR_CACHE.get(cache_key)
    if cached is not None and cached.is_dir():
        return cached
    root = resolve_plugin_root()
    for raw in (env_suite, env_pdata):
        if raw:
            cand = Path(raw).expanduser().resolve(strict=False)
            if not _is_inside_or_equal(cand, root):
                cand.mkdir(parents=True, exist_ok=True)
                _DATA_DIR_CACHE[cache_key] = cand
                return cand
    home_gemini = Path.home() / ".gemini"
    agy_host_base = home_gemini / "antigravity" / "plugin_data"
    if agy_host_base.is_dir():
        target = (agy_host_base / PLUGIN_NAME).resolve()
        target.mkdir(parents=True, exist_ok=True)
        _DATA_DIR_CACHE[cache_key] = target
        return target
    fallback = (home_gemini / "plugin-data" / PLUGIN_NAME).resolve()
    fallback.mkdir(parents=True, exist_ok=True)
    _DATA_DIR_CACHE[cache_key] = fallback
    return fallback


def _normalize_base_dir(data_dir: Path | str | None) -> Path:
    if data_dir is None:
        return resolve_plugin_data_dir()
    if isinstance(data_dir, str):
        cleaned = data_dir.strip()
        return Path(cleaned) if cleaned else resolve_plugin_data_dir()
    return Path(data_dir)


def presence_db_path(data_dir: Path | str | None = None) -> Path:
    """Caminho do banco SQLite WAL da malha de presença (rejeita overrides dentro do clone)."""
    override = os.environ.get("PRESENCE_MESH_DB", "").strip()
    if override:
        root = resolve_plugin_root()
        cand = Path(override).expanduser().resolve(strict=False)
        if not _is_inside_or_equal(cand, root):
            return cand
    return _normalize_base_dir(data_dir) / "presence_mesh.db"


def updater_state_path(data_dir: Path | str | None = None) -> Path:
    """Caminho do arquivo JSON de controle da janela de 24h do auto-updater."""
    return _normalize_base_dir(data_dir) / "updater_state.json"


def updater_log_path(data_dir: Path | str | None = None) -> Path:
    """Caminho do arquivo de log silencioso do auto-updater e diagnósticos."""
    log_dir = _normalize_base_dir(data_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "updater.log"


def append_diagnostic_log(component: str, message: str, data_dir: Path | str | None = None) -> None:
    """Registra falhas operacionais em $PLUGIN_DATA/logs/updater.log sem poluir stdout."""
    log_file = updater_log_path(data_dir)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(f"[{ts}] [{component}] {message}\n")


def atomic_write_json_text(target: Path, json_text: str) -> None:
    """Grava texto JSON de forma atômica no mesmo diretório usando arquivo temporário único + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    replaced = False
    fd_owned = True
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
        fd_owned = False
        with fh:
            fh.write(json_text)
        for attempt in range(4):
            try:
                os.replace(tmp_path, target)
                replaced = True
                return
            except OSError as exc:
                is_win_lock = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
                if not is_win_lock or attempt == 3:
                    raise
                time.sleep(0.015 * (attempt + 1))
    finally:
        if fd_owned:
            os.close(fd)
        if not replaced:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as exc:
                sys.stderr.write(f"[plugin_data_paths] Falha ao remover temporário {tmp_path.name}: {exc}\n")


def managed_venv_dir(data_dir: Path | str | None = None) -> Path:
    """Caminho do ambiente virtual gerenciado fora da árvore Git."""
    return _normalize_base_dir(data_dir) / ".venv"


def managed_venv_python(data_dir: Path | str | None = None) -> Path:
    """Caminho esperado do executável Python dentro da .venv gerenciada."""
    vdir = managed_venv_dir(data_dir)
    return vdir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def project_sql_state_dir(data_dir: Path | str | None = None) -> Path:
    """Diretório em $PLUGIN_DATA para registrar o SHA-256 aplicado de .agents/project.sql por workspace."""
    return _normalize_base_dir(data_dir) / "project_sql_state"


def project_db_backups_dir(data_dir: Path | str | None = None) -> Path:
    """Diretório em $PLUGIN_DATA para backups seguros de .agents/project.db antes de auto-reparo."""
    return _normalize_base_dir(data_dir) / "project_db_backups"


def code_intel_cache_dir(data_dir: Path | str | None = None) -> Path:
    """Diretório em $PLUGIN_DATA para cache incremental de AST/símbolos por workspace."""
    return _normalize_base_dir(data_dir) / "code_intel_cache"


def worktrees_dir(data_dir: Path | str | None = None) -> Path:
    """Diretório em $PLUGIN_DATA para git worktrees isolados gerenciados pela suíte."""
    return _normalize_base_dir(data_dir) / "worktrees"


def eval_runs_dir(data_dir: Path | str | None = None) -> Path:
    """Diretório em $PLUGIN_DATA para workspaces isolados de execuções de evals comportamentais."""
    return _normalize_base_dir(data_dir) / "eval_runs"


def eval_scorecards_dir(data_dir: Path | str | None = None) -> Path:
    """Diretório em $PLUGIN_DATA para scorecards JSON e Markdown de evals comportamentais."""
    return _normalize_base_dir(data_dir) / "eval_scorecards"


if __name__ == "__main__":
    from suite.policies.update_schedule_policy import compute_requirements_digest

    req = resolve_plugin_root() / "requirements.txt"
    print(compute_requirements_digest(req.read_text(encoding="utf-8")) if req.is_file() else "")

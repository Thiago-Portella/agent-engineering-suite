# Role: adapter
"""Adaptador que resolve e normaliza project_meta.verify_cmd do banco .agents/project.db."""

from __future__ import annotations

import os
import shlex
import sqlite3
from contextlib import closing
from pathlib import Path

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, SchemaDowngradeError
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.policies.verify_command_policy import validate_verify_cmd_tokens

_PYTHON_NAMES = frozenset({"python", "python3", "python.exe"})
_WIN_NODE_CMD_NAMES = frozenset({"npm", "npx", "pnpm", "yarn"})


def _normalize_executable(tokens: list[str]) -> list[str]:
    """Normaliza executáveis conhecidos (Python real e wrappers .cmd do Node no Windows)."""
    if not tokens:
        return tokens
    normalized = list(tokens)
    head = normalized[0]
    head_low = head.lower()
    if head_low in _PYTHON_NAMES and not Path(head).is_file():
        normalized[0] = resolve_real_python_executable()
    elif os.name == "nt" and head_low in _WIN_NODE_CMD_NAMES and not head_low.endswith(".cmd"):
        normalized[0] = f"{head}.cmd"
    return normalized


def resolve_project_verify_command(ws_root: Path) -> tuple[list[str] | None, str | None]:
    """Lê project_meta.verify_cmd no SQLite somente leitura, valida tokens e normaliza o executável.

    Retorna:
    - (None, None): store ausente ou verify_cmd vazio (fallback limpo para detect_workspace_stack).
    - (None, reason): verify_cmd presente porém sintaticamente inválido ou inseguro.
    - (tokens, None): comando seguro e normalizado pronto para subprocess sem shell=True.
    """
    root = Path(ws_root).resolve()
    if not ProjectDbCoreAdapter.has_project_store(root):
        return None, None

    raw_cmd = ""
    try:
        with closing(ProjectDbCoreAdapter.connect_ro(root)) as conn:
            row = conn.execute("SELECT value FROM project_meta WHERE key = 'verify_cmd';").fetchone()
            if row is not None and row[0] is not None:
                raw_cmd = str(row[0]).strip()
    except (sqlite3.Error, SchemaDowngradeError) as exc:
        return None, f"Falha ao ler project_meta.verify_cmd: {exc}"

    if not raw_cmd:
        return None, None

    try:
        tokens = shlex.split(raw_cmd, posix=(os.name != "nt"))
    except ValueError as exc:
        return None, f"verify_cmd inválido (erro de aspas/sintaxe): {exc}"

    if os.name == "nt":
        # No Windows com posix=False, shlex preserva aspas externas nos argumentos.
        tokens = [
            tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in {'"', "'"} else tok
            for tok in tokens
        ]

    ok, reason = validate_verify_cmd_tokens(tokens)
    if not ok:
        return None, reason

    return _normalize_executable(tokens), None

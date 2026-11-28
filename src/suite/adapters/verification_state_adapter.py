# Role: adapter
"""Adaptador JSON atômico em PLUGIN_DATA para verificação e mutação segura sem shell=True."""

import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import (
    append_diagnostic_log,
    atomic_write_json_text,
    verification_state_path,
)
from suite.policies.code_hygiene_policy import CODE_EXTENSIONS
from suite.policies.mutation_policy import generate_single_ast_mutants

ALLOWED_TEST_RUNNERS = frozenset(
    {"pytest", "python", "python3", "python.exe", "py", "py.exe", "uv", "poetry"}
)


def resolve_state_file(state_file: Path | str | None = None) -> Path:
    """Resolve o caminho efetivo do arquivo de estado fora do repositório Git."""
    return Path(state_file) if state_file is not None else verification_state_path()


def load_verification_state(state_file: Path | str | None = None) -> dict[str, Any]:
    """Carrega o mapa de estado das conversas registrando falhas de leitura em log."""
    target = resolve_state_file(state_file)
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        append_diagnostic_log("verification", f"Falha ao ler {target}: {exc}")
        return {}


def save_verification_state(state: dict[str, Any], state_file: Path | str | None = None) -> None:
    """Persiste atomicamente o estado de verificação em UTF-8."""
    target = resolve_state_file(state_file)
    try:
        atomic_write_json_text(target, json.dumps(state, ensure_ascii=False))
    except OSError as exc:
        append_diagnostic_log("verification", f"Falha ao gravar {target}: {exc}")


def read_target_file_snapshot(file_path: str) -> tuple[bool, str]:
    """Lê a existência e o conteúdo textual atual de um arquivo no disco."""
    target = Path(file_path)
    if not target.is_file():
        return False, ""
    return True, target.read_text(encoding="utf-8", errors="replace")


def _ensure_conv_entry(state: dict[str, Any], conv_id: str) -> dict[str, Any]:
    entry = state.get(conv_id)
    if not isinstance(entry, dict):
        entry = {}
        state[conv_id] = entry
    return entry


def mark_code_dirty(conv_id: str, file_path: str, state_file: Path | str | None = None) -> None:
    """Marca a sessão com código alterado pendente de suíte completa."""
    state = load_verification_state(state_file)
    entry = _ensure_conv_entry(state, conv_id)
    touched = list(entry.get("touched_files") or [])
    norm = str(Path(file_path))
    if norm not in touched:
        touched.append(norm)
    entry["touched_files"] = touched[-50:]
    entry["dirty_code"] = True
    entry["last_edit_ts"] = time.time()
    entry["stop_block_count"] = 0
    save_verification_state(state, state_file)


def record_verification_run(
    conv_id: str,
    command: str,
    is_full_suite: bool,
    state_file: Path | str | None = None,
) -> None:
    """Registra execução de ferramenta de teste e limpa dirty_code quando completa."""
    state = load_verification_state(state_file)
    entry = _ensure_conv_entry(state, conv_id)
    entry["last_check_command"] = command[:300]
    entry["last_check_ts"] = time.time()
    if is_full_suite:
        entry["dirty_code"] = False
        entry["stop_block_count"] = 0
    save_verification_state(state, state_file)


def inspect_git_modified_code_files(workspace_dir: str | Path) -> list[Path]:
    """Lista arquivos de código modificados ou não-rastreados via git status."""
    root = Path(workspace_dir)
    if not root.is_dir():
        return []
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if proc.returncode != 0:
            return []
        found: list[Path] = []
        for raw_line in proc.stdout.splitlines():
            if len(raw_line) < 4 or "D" in raw_line[:2]:
                continue
            rel = raw_line[3:].strip().split(" -> ")[-1].strip().strip('"')
            cand = (root / rel).resolve()
            if cand.suffix.lower() in CODE_EXTENSIONS and cand.is_file():
                found.append(cand)
        return found
    except (OSError, subprocess.SubprocessError) as exc:
        append_diagnostic_log("verification", f"Falha em git status ({root}): {exc}")
        return []


def _parse_safe_test_argv(test_command: str) -> list[str]:
    argv = shlex.split(test_command, posix=(os.name != "nt"))
    if os.name == "nt":
        argv = [arg.strip('"') for arg in argv]
    if not argv:
        raise ValueError("Comando de teste vazio.")
    exe_name = Path(argv[0]).name.lower()
    if exe_name not in ALLOWED_TEST_RUNNERS:
        raise ValueError(f"Executável não permitido em mutation-check: '{exe_name}'.")
    return argv


def execute_mutation_trial(
    target_file: str,
    test_command: str,
    max_mutants: int = 12,
    timeout_sec: int = 20,
    allowed_root: Path | None = None,
) -> dict[str, Any]:
    """Executa mutação AST em target_file sem shell=True e com restauração garantida."""
    target_path = Path(target_file).resolve()
    if not target_path.is_file() or target_path.suffix.lower() != ".py":
        return {"success": False, "error": f"Arquivo Python inválido: {target_path}"}
    if allowed_root is not None and not target_path.is_relative_to(allowed_root.resolve()):
        return {"success": False, "error": "Arquivo alvo fora do diretório permitido."}
    try:
        argv = _parse_safe_test_argv(test_command)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

    original_text = target_path.read_text(encoding="utf-8")
    mutants = generate_single_ast_mutants(original_text, max_mutants=max_mutants)
    if not mutants:
        return {"success": True, "mutants_tested": 0, "survived": [], "killed": 0}

    survived: list[dict[str, Any]] = []
    killed = 0
    try:
        for mutant in mutants:
            target_path.write_text(mutant["mutated_code"], encoding="utf-8")
            proc = subprocess.run(
                argv,
                cwd=str(target_path.parent),
                check=False,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
            if proc.returncode == 0:
                survived.append({"line": mutant["line"], "description": mutant["description"]})
            else:
                killed += 1
    finally:
        target_path.write_text(original_text, encoding="utf-8")

    return {"success": len(survived) == 0, "mutants_tested": len(mutants), "killed": killed, "survived": survived}

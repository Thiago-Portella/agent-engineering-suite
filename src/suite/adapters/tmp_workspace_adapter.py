# Role: adapter
"""Adaptador de I/O seguro para .tmp/tasks/<feature>/, limpeza de .tmp/ e coleta de Markdown."""

import json
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MARKDOWN_SCOPE_DIRS = ("docs", "specs", "skills", "agents", "rules")
IGNORED_WALK_DIRS = frozenset({".git", ".tmp", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"})
ACTIVE_SUBTASK_STATUSES = frozenset({"active", "in_progress"})


def _validate_identifier(value: str, label: str) -> str:
    """Rejeita path traversal, separadores de caminho e nomes vazios em identificadores."""
    cleaned = str(value).strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned or not SAFE_ID_RE.match(cleaned):
        raise ValueError(f"Identificador inválido para '{label}': {value!r}")
    return cleaned


def _assert_safe_within(path: Path, boundary: Path, label: str) -> Path:
    """Rejeita symlinks e qualquer caminho resolvido fora da fronteira esperada."""
    if path.is_symlink():
        raise ValueError(f"Symlink não permitido em '{label}': {path.name!r}")
    resolved_path = path.resolve()
    if not resolved_path.is_relative_to(boundary.resolve()):
        raise ValueError(f"Caminho fora da fronteira permitida em '{label}': {path.name!r}")
    return resolved_path


def _is_within_boundary(path: Path, boundary: Path) -> bool:
    return not path.is_symlink() and path.resolve().is_relative_to(boundary.resolve())


def _resolve_tmp_root(workspace: str) -> Path:
    ws_root = Path(workspace).resolve()
    return _assert_safe_within(ws_root / ".tmp", ws_root, ".tmp")


def resolve_workspace_target_path(workspace: str, target_file: str) -> tuple[Path, Path]:
    """Resolve (workspace_root, target_path) garantindo contenção estrita contra path traversal."""
    ws_res = Path(workspace).resolve()
    raw_target = Path(target_file)
    cand = raw_target.resolve() if raw_target.is_absolute() else (ws_res / raw_target).resolve()
    if not cand.is_relative_to(ws_res):
        raise ValueError("Arquivo alvo fora do workspace informado.")
    return ws_res, cand


def _resolve_feature_dir(workspace: str, feature: str) -> Path:
    safe_feature = _validate_identifier(feature, "feature")
    tmp_root = _resolve_tmp_root(workspace)
    tasks_root = _assert_safe_within(tmp_root / "tasks", tmp_root, ".tmp/tasks")
    feature_dir = _assert_safe_within(tasks_root / safe_feature, tasks_root, f"feature:{safe_feature}")
    if feature_dir == tasks_root:
        raise ValueError(f"Caminho fora da fronteira .tmp/tasks: {feature!r}")
    return feature_dir


def _atomic_write_json(target: Path, payload: dict[str, Any], boundary: Path) -> None:
    """Grava JSON de forma atômica via NamedTemporaryFile exclusivo no diretório e os.replace."""
    _assert_safe_within(target, boundary, target.name)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False) as handle:
            tmp_path = Path(handle.name)
            handle.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _read_json_file(path: Path, boundary: Path) -> dict[str, Any]:
    safe_path = _assert_safe_within(path, boundary, path.name)
    data = json.loads(safe_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Conteúdo JSON inválido em '{path.name}': esperado objeto.")
    return data


def read_feature_workspace(workspace: str, feature: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Lê task.json e todos os subtask_*.json de uma feature validada em .tmp/tasks/<feature>/."""
    feature_dir = _resolve_feature_dir(workspace, feature)
    if not feature_dir.is_dir():
        raise FileNotFoundError(f"Feature não encontrada em .agents/project.db nem em .tmp/tasks/{feature}")
    task_path = feature_dir / "task.json"
    task_doc = _read_json_file(task_path, feature_dir) if (task_path.exists() or task_path.is_symlink()) else {"feature": feature, "status": "active"}
    return task_doc, [_read_json_file(p, feature_dir) for p in sorted(feature_dir.glob("subtask_*.json"))]


def _find_subtask_file(feature_dir: Path, subtask_id: str) -> Path:
    safe_id = _validate_identifier(subtask_id, "subtask_id")
    direct = feature_dir / f"subtask_{safe_id}.json"
    if direct.exists() or direct.is_symlink():
        _assert_safe_within(direct, feature_dir, direct.name)
        if direct.is_file():
            return direct
    for candidate in sorted(feature_dir.glob("subtask_*.json")):
        if str(_read_json_file(candidate, feature_dir).get("id", "")).strip() == safe_id:
            return candidate
    raise FileNotFoundError(f"Subtarefa '{safe_id}' não encontrada em '{feature_dir.name}'.")


def complete_subtask_record(workspace: str, feature: str, subtask_id: str, summary: str, agent_id: str | None = None) -> dict[str, Any]:
    """Atualiza atomicamente subtask_NN.json e task.json marcando a subtarefa como concluída."""
    feature_dir = _resolve_feature_dir(workspace, feature)
    if not feature_dir.is_dir():
        raise FileNotFoundError(f"Feature não encontrada em .agents/project.db nem em .tmp/tasks/{feature}")
    sub_path = _find_subtask_file(feature_dir, subtask_id)
    _assert_safe_within(sub_path, feature_dir, sub_path.name)

    now_iso = datetime.now(timezone.utc).isoformat()
    sub_doc = _read_json_file(sub_path, feature_dir)
    sub_doc.update({"status": "completed", "completion_summary": str(summary), "completed_at": now_iso})
    if isinstance(agent_id, str) and agent_id.strip():
        sub_doc["agent_id"] = agent_id.strip()
    _atomic_write_json(sub_path, sub_doc, feature_dir)

    task_path = feature_dir / "task.json"
    task_doc = _read_json_file(task_path, feature_dir) if (task_path.exists() or task_path.is_symlink()) else {"feature": feature, "status": "active"}
    all_subs = [_read_json_file(p, feature_dir) for p in sorted(feature_dir.glob("subtask_*.json"))]
    total = len(all_subs)
    completed_count = sum(1 for item in all_subs if str(item.get("status", "")).lower() == "completed")
    task_doc["total_subtasks"] = total
    task_doc["completed_count"] = completed_count
    if total > 0 and completed_count >= total:
        task_doc["status"] = "completed"
        task_doc["completed_at"] = now_iso
    _atomic_write_json(task_path, task_doc, feature_dir)
    return {
        "feature": feature_dir.name,
        "subtask_id": str(sub_doc.get("id", subtask_id)),
        "agent_id": sub_doc.get("agent_id"),
        "completed_count": completed_count,
        "total_subtasks": total,
        "task_status": str(task_doc.get("status", "active")),
        "completed_at": now_iso,
    }


def _latest_mtime(target: Path) -> float:
    latest = os.lstat(target).st_mtime
    if target.is_symlink() or not target.is_dir():
        return latest
    for root, dirs, files in os.walk(target, followlinks=False):
        root_path = Path(root)
        dirs[:] = [d for d in dirs if not (root_path / d).is_symlink()]
        for name in dirs + files:
            child = root_path / name
            if not child.is_symlink():
                latest = max(latest, os.lstat(child).st_mtime)
    return latest


def _task_effective_mtime(task_dir: Path, task_json: Path) -> float:
    """Usa o carimbo mais recente entre o diretório da tarefa e seu task.json (registro canônico)."""
    latest = os.lstat(task_dir).st_mtime
    if not task_json.is_symlink() and task_json.is_file():
        latest = max(latest, os.lstat(task_json).st_mtime)
    return latest


def collect_tmp_entries(workspace: str) -> tuple[list[dict[str, Any]], float]:
    """Coleta metadados de .tmp/external-context/* e .tmp/tasks/* sem seguir symlinks externos."""
    ws_root = Path(workspace).resolve()
    tmp_root = _resolve_tmp_root(workspace)
    now_ts = time.time()
    entries: list[dict[str, Any]] = []
    if not tmp_root.is_dir():
        return entries, now_ts

    ext_dir = tmp_root / "external-context"
    if _is_within_boundary(ext_dir, tmp_root) and ext_dir.is_dir():
        for item in sorted(ext_dir.iterdir()):
            if _is_within_boundary(item, ext_dir):
                entries.append({"kind": "external_context", "path": item.relative_to(ws_root).as_posix(), "mtime": _latest_mtime(item)})

    tasks_dir = tmp_root / "tasks"
    if _is_within_boundary(tasks_dir, tmp_root) and tasks_dir.is_dir():
        for item in sorted(tasks_dir.iterdir()):
            if not _is_within_boundary(item, tasks_dir) or not item.is_dir():
                continue
            task_json = item / "task.json"
            status = "active"
            if task_json.exists() or task_json.is_symlink():
                try:
                    status = str(_read_json_file(task_json, item).get("status", "active")).strip().lower()
                except (OSError, ValueError):
                    status = "active"
            has_in_progress = False
            for sub_file in sorted(item.glob("subtask_*.json")):
                try:
                    if str(_read_json_file(sub_file, item).get("status", "")).strip().lower() in ACTIVE_SUBTASK_STATUSES:
                        has_in_progress = True
                        break
                except (OSError, ValueError):
                    has_in_progress = True
                    break
            entries.append({"kind": "task", "path": item.relative_to(ws_root).as_posix(), "mtime": _task_effective_mtime(item, task_json), "status": status, "has_in_progress": has_in_progress})
    return entries, now_ts


def remove_tmp_entries(workspace: str, relative_paths: list[str]) -> list[str]:
    """Remove com segurança apenas alvos contidos estritamente em <workspace>/.tmp/."""
    ws_root = Path(workspace).resolve()
    tmp_root = _resolve_tmp_root(workspace)
    removed: list[str] = []
    for rel in relative_paths:
        raw_target = ws_root / rel
        if not raw_target.parent.resolve().is_relative_to(tmp_root):
            raise ValueError(f"Tentativa de remoção fora de .tmp/: {rel!r}")
        if raw_target.is_symlink():
            raw_target.unlink()
            removed.append(rel)
            continue
        target = raw_target.resolve()
        if not target.is_relative_to(tmp_root) or target == tmp_root:
            raise ValueError(f"Tentativa de remoção fora de .tmp/: {rel!r}")
        if not target.exists():
            continue
        shutil.rmtree(target) if target.is_dir() else target.unlink()
        removed.append(rel)
    return removed


def collect_markdown_workspace(workspace: str) -> tuple[dict[str, str], set[str]]:
    """Coleta .md do escopo oficial e caminhos POSIX existentes em uma única travessia sem symlinks."""
    ws_root = Path(workspace).resolve()
    official_md: dict[str, Path] = {}
    all_md: dict[str, Path] = {}
    existing_paths: set[str] = set()
    for root, dirs, files in os.walk(ws_root, followlinks=False):
        root_path = Path(root)
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_WALK_DIRS and _is_within_boundary(root_path / d, ws_root))
        for dname in dirs:
            existing_paths.add((root_path / dname).relative_to(ws_root).as_posix())
        for fname in sorted(files):
            fpath = root_path / fname
            if not _is_within_boundary(fpath, ws_root):
                continue
            rel = fpath.relative_to(ws_root).as_posix()
            existing_paths.add(rel)
            if fname.lower().endswith(".md"):
                all_md[rel] = fpath
                if rel == "README.md" or rel.split("/", 1)[0] in MARKDOWN_SCOPE_DIRS:
                    official_md[rel] = fpath
    selected = official_md if official_md else all_md
    return {rel: path.read_text(encoding="utf-8", errors="replace") for rel, path in sorted(selected.items())}, existing_paths

# Role: policy
"""Política pura de grafo de subtarefas (DAG), seleção de lote paralelo e expiração de .tmp/."""

import heapq
import posixpath
from typing import Any

SECONDS_PER_DAY = 86400.0
ACTIVE_TASK_STATUSES = frozenset({"active", "in_progress"})


def normalize_target_path(raw_path: str) -> str:
    """Normaliza um caminho de arquivo para formato POSIX relativo estável."""
    text = str(raw_path).strip().replace("\\", "/")
    if not text:
        return ""
    normalized = posixpath.normpath(text)
    if normalized == ".":
        return ""
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.rstrip("/")


def extract_subtask_files(subtask: dict[str, Any]) -> list[str]:
    """Agrega e deduplica arquivos alvo presentes em files, deliverables e target_files."""
    normalized: list[str] = []
    seen_lower: set[str] = set()
    for key in ("files", "deliverables", "target_files"):
        candidate = subtask.get(key)
        if not isinstance(candidate, list):
            continue
        for item in candidate:
            norm = normalize_target_path(str(item))
            lower_key = norm.lower()
            if norm and lower_key not in seen_lower:
                seen_lower.add(lower_key)
                normalized.append(norm)
    return normalized


def _detect_cycle_nodes(subtasks: list[dict[str, Any]]) -> list[str]:
    """Detecta de forma determinística os nós pertencentes ou bloqueados por ciclos via algoritmo de Kahn."""
    by_id: dict[str, dict[str, Any]] = {}
    for sub in subtasks:
        sid = str(sub.get("id", "")).strip()
        if sid:
            by_id[sid] = sub

    in_degree: dict[str, int] = {sid: 0 for sid in by_id}
    dependents: dict[str, list[str]] = {sid: [] for sid in by_id}
    for sid, sub in by_id.items():
        deps = sub.get("depends_on") or []
        if not isinstance(deps, list):
            continue
        unique_deps = {str(dep).strip() for dep in deps if str(dep).strip() in by_id}
        for dep_id in sorted(unique_deps):
            dependents[dep_id].append(sid)
            in_degree[sid] += 1

    heap: list[str] = [sid for sid, deg in in_degree.items() if deg == 0]
    heapq.heapify(heap)
    visited: set[str] = set()
    while heap:
        current = heapq.heappop(heap)
        visited.add(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                heapq.heappush(heap, nxt)

    return sorted(sid for sid in by_id if sid not in visited)


def evaluate_task_graph(subtasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Avalia contagens de progresso, dependências ausentes e ciclos no DAG de subtarefas."""
    total = len(subtasks)
    completed = 0
    in_progress = 0
    pending = 0
    blocked = 0
    known_ids = {str(sub.get("id", "")).strip() for sub in subtasks if str(sub.get("id", "")).strip()}
    missing_dependencies: list[dict[str, str]] = []

    for sub in subtasks:
        status = str(sub.get("status", "pending")).strip().lower()
        if status == "completed":
            completed += 1
        elif status == "in_progress":
            in_progress += 1
        elif status == "blocked":
            blocked += 1
        else:
            pending += 1

        sid = str(sub.get("id", "")).strip()
        deps = sub.get("depends_on") or []
        if isinstance(deps, list):
            for dep in deps:
                dep_id = str(dep).strip()
                if dep_id and dep_id not in known_ids:
                    missing_dependencies.append({"id": sid, "missing_dependency": dep_id})

    cycle_nodes = _detect_cycle_nodes(subtasks)
    percent = round((completed / total) * 100.0, 2) if total > 0 else 0.0
    return {
        "total": total,
        "completed": completed,
        "in_progress": in_progress,
        "pending": pending,
        "blocked": blocked,
        "percent": percent,
        "has_cycle": bool(cycle_nodes),
        "cycle_nodes": cycle_nodes,
        "missing_dependencies": missing_dependencies,
    }


def select_ready_batch(subtasks: list[dict[str, Any]], max_parallel: int = 4) -> dict[str, Any]:
    """Seleciona o próximo lote determinístico de subtarefas prontas com disjunção estrita de arquivos."""
    if max_parallel <= 0:
        return {"batch": [], "deferred_conflicts": []}

    status_by_id = {
        str(sub.get("id", "")).strip(): str(sub.get("status", "pending")).strip().lower()
        for sub in subtasks
        if str(sub.get("id", "")).strip()
    }

    has_active_execution = False
    file_owners: dict[str, str] = {}
    active_subtasks = sorted(
        (
            sub
            for sub in subtasks
            if str(sub.get("id", "")).strip()
            and str(sub.get("status", "pending")).strip().lower() in ACTIVE_TASK_STATUSES
        ),
        key=lambda item: str(item.get("id", "")).strip(),
    )
    for sub in active_subtasks:
        has_active_execution = True
        sid = str(sub.get("id", "")).strip()
        for path_key in extract_subtask_files(sub):
            file_owners.setdefault(path_key.lower(), sid)

    eligible: list[dict[str, Any]] = []
    for sub in subtasks:
        sid = str(sub.get("id", "")).strip()
        status = str(sub.get("status", "pending")).strip().lower()
        if not sid or status != "pending":
            continue
        deps = sub.get("depends_on") or []
        if isinstance(deps, list) and all(status_by_id.get(str(d).strip()) == "completed" for d in deps if str(d).strip()):
            eligible.append(sub)

    eligible.sort(key=lambda item: str(item.get("id", "")).strip())

    batch: list[dict[str, Any]] = []
    deferred_conflicts: list[dict[str, Any]] = []

    for sub in eligible:
        if len(batch) >= max_parallel:
            break

        sid = str(sub.get("id", "")).strip()
        is_parallel = sub.get("parallel", True) is not False
        norm_files = extract_subtask_files(sub)

        if not is_parallel:
            if not batch and not has_active_execution:
                selected = dict(sub)
                selected["files"] = norm_files
                batch.append(selected)
                break
            continue

        overlapping = [f for f in norm_files if f.lower() in file_owners]
        if overlapping:
            owner_id = file_owners[overlapping[0].lower()]
            deferred_conflicts.append(
                {
                    "id": sid,
                    "conflicts_with": owner_id,
                    "files": overlapping,
                }
            )
            continue

        selected = dict(sub)
        selected["files"] = norm_files
        batch.append(selected)
        for path_key in norm_files:
            file_owners[path_key.lower()] = sid

    return {"batch": batch, "deferred_conflicts": deferred_conflicts}


def plan_tmp_cleanup(
    entries: list[dict[str, Any]],
    now_ts: float,
    external_days: int = 7,
    task_days: int = 30,
) -> dict[str, Any]:
    """Calcula de forma pura quais itens em .tmp/ devem ser removidos ou preservados."""
    remove: list[dict[str, Any]] = []
    keep: list[dict[str, Any]] = []
    ext_threshold = max(0, int(external_days)) * SECONDS_PER_DAY
    task_threshold = max(0, int(task_days)) * SECONDS_PER_DAY

    for entry in entries:
        kind = str(entry.get("kind", "")).strip().lower()
        path = normalize_target_path(str(entry.get("path", "")))
        mtime = float(entry.get("mtime", now_ts))
        age_seconds = max(0.0, float(now_ts) - mtime)
        record = {"kind": kind, "path": path, "age_days": round(age_seconds / SECONDS_PER_DAY, 2)}

        if kind == "external_context":
            if age_seconds > ext_threshold:
                record["reason"] = f"expired_external_context>{external_days}d"
                remove.append(record)
            else:
                record["reason"] = "within_external_ttl"
                keep.append(record)
        elif kind == "task":
            status = str(entry.get("status", "active")).strip().lower()
            has_in_progress = bool(entry.get("has_in_progress", False))
            if status in ACTIVE_TASK_STATUSES or has_in_progress:
                record["reason"] = "protected_active_task"
                keep.append(record)
            elif status == "completed" and age_seconds > task_threshold:
                record["reason"] = f"expired_completed_task>{task_days}d"
                remove.append(record)
            else:
                record["reason"] = "retained_task"
                keep.append(record)
        else:
            record["reason"] = "unknown_kind_preserved"
            keep.append(record)

    return {"remove": remove, "keep": keep}

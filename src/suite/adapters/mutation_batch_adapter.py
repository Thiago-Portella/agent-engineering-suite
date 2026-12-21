# Role: adapter
"""Orquestrador paralelo multi-arquivo de mutação AST com orçamento acotado de workers."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from suite.adapters.mutation_runner_adapter import run_isolated_mutation_trial
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.policies.code_hygiene_policy import is_test_code_file
from suite.policies.mutation_scope_policy import (
    TestReferenceIndex,
    collect_sources_covered_by_targets,
    find_referencing_test_files_indexed,
    select_pytest_argv_targets,
    should_disable_pytest_autoload,
)

PURE_ROLE_RE = re.compile(r"^\s*#\s*Role:\s*(policy|value)\b", re.IGNORECASE | re.MULTILINE)
MUTABLE_ROLE_RE = re.compile(r"^\s*#\s*Role:\s*(policy|value|entity|service|adapter|controller)\b", re.IGNORECASE | re.MULTILINE)


def compute_mutation_worker_budget(file_count: int, *, total_workers: int | None = None) -> tuple[int, int]:
    """Divide orçamento total acotado entre arquivos e mutantes sem oversubscription."""
    raw_budget = os.cpu_count() or 2 if total_workers is None else int(total_workers)
    total_budget = min(6, max(2, raw_budget))
    if file_count <= 1:
        return (1, min(4, total_budget))
    file_workers = min(file_count, total_budget)
    per_file_workers = max(1, total_budget // file_workers)
    return (file_workers, per_file_workers)


def _prepare_mutation_jobs(
    ws_root: Path,
    touched_files: Sequence[str],
    rel_to_path: Mapping[str, Path],
    rel_test_sources: Mapping[str, str],
    ordered_exec_keys: Sequence[str],
    test_ref_index: TestReferenceIndex,
    diff_lines_cf: Mapping[str, set[int]],
    effective_py: str,
    custom_mut_cmd: str,
) -> list[tuple[Path, str, bool, set[int] | None]]:
    jobs: list[tuple[Path, str, bool, set[int] | None]] = []
    for tf in touched_files:
        raw_tp = Path(tf)
        tp = raw_tp.resolve() if raw_tp.is_absolute() else (ws_root / raw_tp).resolve()
        if tp.suffix.lower() != ".py" or not tp.is_file() or not tp.is_relative_to(ws_root):
            continue
        target_rel = str(tp.relative_to(ws_root)).replace("\\", "/")
        if target_rel in rel_to_path or is_test_code_file(target_rel):
            continue
        hdr = "\n".join(tp.read_text(encoding="utf-8", errors="ignore").splitlines()[:5])
        is_pure = bool(PURE_ROLE_RE.search(hdr))
        if not (is_pure or MUTABLE_ROLE_RE.search(hdr)):
            continue
        diff_lines = diff_lines_cf.get(target_rel.casefold())
        if not is_pure and not diff_lines:
            continue
        selected_rel = find_referencing_test_files_indexed(target_rel, test_ref_index, ordered_exec_keys) if ordered_exec_keys else []
        candidate_rel = [k for k in (selected_rel or ordered_exec_keys) if k in rel_to_path]
        if not custom_mut_cmd and not candidate_rel:
            continue
        compact_targets = select_pytest_argv_targets(candidate_rel, ordered_exec_keys)
        covered_sources = collect_sources_covered_by_targets(compact_targets, rel_test_sources) if compact_targets else list(rel_test_sources.values())
        mut_argv = [effective_py.replace("\\", "/"), "-B", "-m", "pytest", *compact_targets, "-q", "-p", "no:cacheprovider", "--tb=no"]
        cmd = custom_mut_cmd or shlex.join(mut_argv)
        jobs.append((tp, cmd, should_disable_pytest_autoload(covered_sources), diff_lines if diff_lines else None))
    return jobs


def run_parallel_mutation_batch(
    ws_root: Path,
    touched_files: Sequence[str],
    rel_to_path: Mapping[str, Path],
    rel_test_sources: Mapping[str, str],
    ordered_exec_keys: Sequence[str],
    test_ref_index: TestReferenceIndex,
    diff_lines_cf: Mapping[str, set[int]],
    *,
    effective_py: str,
    custom_mut_cmd: str = "",
    max_auto_mutants: int = 4,
    mut_timeout: int = 30,
    trial_fn: Callable[..., dict[str, Any]] | None = None,
    total_workers: int | None = None,
) -> dict[str, Any]:
    """Executa mutação AST cross-arquivo em paralelo preservando ordem determinística de detalhes."""
    root_res = Path(ws_root).resolve()
    jobs = _prepare_mutation_jobs(
        root_res,
        touched_files,
        rel_to_path,
        rel_test_sources,
        ordered_exec_keys,
        test_ref_index,
        diff_lines_cf,
        effective_py,
        custom_mut_cmd,
    )
    file_workers, per_file_workers = compute_mutation_worker_budget(len(jobs), total_workers=total_workers)
    if not jobs:
        return {
            "ok": True,
            "fatal_error": None,
            "mutants_tested": 0,
            "mutants_killed": 0,
            "mutants_survived": 0,
            "details": [],
            "file_workers": file_workers,
            "per_file_workers": per_file_workers,
        }

    effective_trial = trial_fn or run_isolated_mutation_trial

    def _run_job(job: tuple[Path, str, bool, set[int] | None]) -> tuple[Path, dict[str, Any]]:
        tp, cmd, disable_autoload, target_lines = job
        res = effective_trial(
            str(tp),
            cmd,
            max_mutants=max_auto_mutants,
            timeout_sec=mut_timeout,
            cwd_override=root_res,
            disable_plugin_autoload=disable_autoload,
            stop_on_first_survivor=False,
            fast=True,
            use_cache=True,
            target_lines=target_lines,
            precomputed_test_entries=rel_test_sources,
            test_reference_index=test_ref_index,
            max_workers=per_file_workers,
        )
        return (tp, res)

    if len(jobs) == 1:
        ordered_results = [_run_job(jobs[0])]
    else:
        with ThreadPoolExecutor(max_workers=file_workers) as pool:
            futs = [pool.submit(_run_job, job) for job in jobs]
            ordered_results = [fut.result() for fut in futs]

    mutants_tested = 0
    mutants_killed = 0
    total_surv = 0
    details: list[dict[str, Any]] = []
    fatal_error: str | None = None
    for tp, mres in ordered_results:
        mutants_tested += int(mres.get("mutants_tested") or 0)
        mutants_killed += int(mres.get("killed") or 0)
        surv = list(mres.get("survived") or [])
        if not mres.get("success", False) and not surv:
            mut_err = str(mres.get("error") or f"Erro interno na mutação de '{tp.name}'.")
            append_diagnostic_log("verification", f"Mutação falhou em {tp.name}: {mut_err}")
            if fatal_error is None:
                fatal_error = f"Falha na mutação automática de '{tp.name}': {mut_err}"
            continue
        total_surv += len(surv)
        details.extend({"file": tp.name, **s} for s in surv)

    return {
        "ok": fatal_error is None and total_surv == 0,
        "fatal_error": fatal_error,
        "mutants_tested": mutants_tested,
        "mutants_killed": mutants_killed,
        "mutants_survived": total_surv,
        "details": details,
        "file_workers": file_workers,
        "per_file_workers": per_file_workers,
    }


__all__ = ["MUTABLE_ROLE_RE", "PURE_ROLE_RE", "compute_mutation_worker_budget", "run_parallel_mutation_batch"]

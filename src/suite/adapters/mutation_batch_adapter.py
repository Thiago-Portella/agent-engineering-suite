# Role: adapter
"""Orquestrador paralelo multi-arquivo de mutação AST com orçamento acotado de workers."""

from __future__ import annotations

import inspect
import json
import os
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from suite.adapters.mutation_runner_adapter import run_isolated_mutation_trial
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.ts_mutation_adapter import find_nearest_ts_subproject_root, run_isolated_ts_mutation_trial
from suite.policies.change_impact_policy import is_dirty_tracked_file
from suite.policies.code_hygiene_policy import is_js_ts_tooling_or_declaration_file, is_test_code_file
from suite.policies.mutation_scope_policy import (
    TestReferenceIndex,
    collect_sources_covered_by_targets,
    find_referencing_test_files_indexed,
    select_pytest_argv_targets,
    should_disable_pytest_autoload,
)
from suite.policies.ts_mutation_policy import (
    TS_CODE_SUFFIXES,
    TS_MUTATION_ROLE_RE,
    TS_PURE_ROLE_RE,
    find_ts_referencing_tests,
    is_ts_test_file,
)

PURE_ROLE_RE = re.compile(r"^\s*#\s*Role:\s*(policy|value)\b", re.IGNORECASE | re.MULTILINE)
MUTABLE_ROLE_RE = re.compile(r"^\s*#\s*Role:\s*(policy|value|entity|service|adapter|controller)\b", re.IGNORECASE | re.MULTILINE)
_NODE_MUT_RUNNERS = frozenset({"npm", "npx", "pnpm", "yarn", "bun", "vitest", "jest", "mocha", "node"})


def compute_mutation_worker_budget(file_count: int, *, total_workers: int | None = None) -> tuple[int, int]:
    """Divide orçamento total acotado entre arquivos e mutantes sem oversubscription."""
    raw_budget = os.cpu_count() or 2 if total_workers is None else int(total_workers)
    total_budget = min(6, max(2, raw_budget))
    if file_count <= 1:
        return (1, min(4, total_budget))
    file_workers = min(file_count, total_budget)
    per_file_workers = max(1, total_budget // file_workers)
    return (file_workers, per_file_workers)


def _accepts_kwarg(fn: Callable[..., Any], kw_name: str) -> bool:
    try:
        return any(
            p.kind == inspect.Parameter.VAR_KEYWORD or p.name == kw_name
            for p in inspect.signature(fn).parameters.values()
        )
    except (TypeError, ValueError):
        return True


def _parse_node_custom_cmd(custom_mut_cmd: str) -> list[str]:
    if not custom_mut_cmd:
        return []
    try:
        tokens = shlex.split(custom_mut_cmd, posix=(os.name != "nt"))
    except ValueError as exc:
        append_diagnostic_log("verification", f"Falha ao dividir custom_mut_cmd TS '{custom_mut_cmd}': {exc}")
        return []
    if not tokens:
        return []
    head = Path(tokens[0].replace("\\", "/")).stem.lower()
    return tokens if head in _NODE_MUT_RUNNERS else []


def _collect_subproject_ts_tests(
    ws_root: Path,
    subproj_root: Path,
    rel_test_sources: Mapping[str, str],
) -> dict[str, str]:
    scoped: dict[str, str] = {}
    for raw_rel, src in rel_test_sources.items():
        if not is_ts_test_file(raw_rel):
            continue
        rel_path = (ws_root / raw_rel).resolve(strict=False)
        if not rel_path.is_relative_to(subproj_root):
            continue
        scoped[rel_path.relative_to(subproj_root).as_posix()] = src
    return scoped


def _build_ts_job_command(subproj_root: Path, matched_tests: list[str], custom_mut_cmd: str) -> list[str]:
    node_custom = _parse_node_custom_cmd(custom_mut_cmd)
    if node_custom and not matched_tests:
        return node_custom
    pkg_data: dict[str, Any] = {}
    pkg_file = subproj_root / "package.json"
    if pkg_file.is_file():
        try:
            loaded = json.loads(pkg_file.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(loaded, dict):
                pkg_data = loaded
        except (OSError, ValueError) as exc:
            append_diagnostic_log("verification", f"Falha ao ler package.json em '{subproj_root}': {exc}")
    scripts = pkg_data.get("scripts") if isinstance(pkg_data.get("scripts"), dict) else {}
    deps = {
        **(pkg_data.get("dependencies") if isinstance(pkg_data.get("dependencies"), dict) else {}),
        **(pkg_data.get("devDependencies") if isinstance(pkg_data.get("devDependencies"), dict) else {}),
    }
    test_script = str(scripts.get("test") or "").lower()
    if "vitest" in deps or "vitest" in test_script:
        return ["npx", "vitest", "run", *matched_tests] if matched_tests else ["npx", "vitest", "run"]
    if "jest" in deps or "jest" in test_script:
        return ["npx", "jest", "--runInBand", *matched_tests] if matched_tests else ["npx", "jest", "--runInBand"]
    return node_custom if node_custom else ["npm", "test"]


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
) -> list[tuple[str, Path, Any, bool, set[int] | None]]:
    jobs: list[tuple[str, Path, Any, bool, set[int] | None]] = []
    seen_targets: set[str] = set()
    for tf in touched_files:
        raw_tp = Path(tf)
        tp = raw_tp.resolve() if raw_tp.is_absolute() else (ws_root / raw_tp).resolve()
        if not tp.is_file() or not tp.is_relative_to(ws_root):
            continue
        target_key = str(tp.resolve(strict=False)).casefold()
        if target_key in seen_targets:
            continue
        seen_targets.add(target_key)
        suffix = tp.suffix.lower()
        target_rel = str(tp.relative_to(ws_root)).replace("\\", "/")
        if suffix == ".py":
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
            jobs.append(("py", tp, cmd, should_disable_pytest_autoload(covered_sources), diff_lines if diff_lines else None))
        elif suffix in TS_CODE_SUFFIXES:
            if (
                target_rel in rel_to_path
                or is_test_code_file(target_rel)
                or is_ts_test_file(target_rel)
                or is_js_ts_tooling_or_declaration_file(target_rel)
                or not is_dirty_tracked_file(target_rel)
            ):
                continue
            try:
                hdr = "\n".join(tp.read_text(encoding="utf-8", errors="ignore").splitlines()[:5])
            except OSError as exc:
                append_diagnostic_log("verification", f"Falha ao ler cabeçalho TS de '{tp}': {exc}")
                continue
            is_pure_ts = bool(TS_PURE_ROLE_RE.search(hdr))
            if not (is_pure_ts or TS_MUTATION_ROLE_RE.search(hdr)):
                continue
            diff_lines = diff_lines_cf.get(target_rel.casefold())
            if not is_pure_ts and not diff_lines:
                continue
            subproj_root = find_nearest_ts_subproject_root(tp, ws_root)
            scoped_ts_tests = _collect_subproject_ts_tests(ws_root, subproj_root, rel_test_sources)
            if not scoped_ts_tests and not _parse_node_custom_cmd(custom_mut_cmd):
                continue
            target_sub_rel = tp.relative_to(subproj_root).as_posix() if tp.is_relative_to(subproj_root) else tp.name
            matched_ts = find_ts_referencing_tests(target_sub_rel, scoped_ts_tests) if scoped_ts_tests else []
            ts_cmd = _build_ts_job_command(subproj_root, matched_ts, custom_mut_cmd)
            jobs.append(("ts", tp, ts_cmd, False, diff_lines if diff_lines else None))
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
    ts_trial_fn: Callable[..., dict[str, Any]] | None = None,
    ts_runner: Callable[..., Any] | None = None,
    total_workers: int | None = None,
) -> dict[str, Any]:
    """Executa mutação AST cross-arquivo (Python e TS/JS) em paralelo preservando ordem determinística."""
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
    effective_ts_trial = ts_trial_fn or run_isolated_ts_mutation_trial
    pass_ts_runner = ts_runner is not None and _accepts_kwarg(effective_ts_trial, "runner")

    def _run_job(job: tuple[str, Path, Any, bool, set[int] | None]) -> tuple[Path, dict[str, Any]]:
        kind, tp, cmd, disable_autoload, target_lines = job
        if kind == "ts":
            ts_kwargs: dict[str, Any] = {
                "max_mutants": max_auto_mutants,
                "timeout_sec": mut_timeout,
                "test_command": cmd,
            }
            if pass_ts_runner:
                ts_kwargs["runner"] = ts_runner
            res = effective_ts_trial(str(tp), root_res, target_lines, **ts_kwargs)
            return (tp, res)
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

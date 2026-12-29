# Role: adapter
"""Adaptador de diff-coverage TypeScript/JS lendo LCOV e Istanbul/V8 JSON com contenção anti-traversal."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.ts_mutation_adapter import find_nearest_ts_subproject_root
from suite.policies.code_hygiene_policy import (
    IGNORED_GENERATED_DIR_PARTS,
    is_js_ts_tooling_or_declaration_file,
    is_test_code_file,
)
from suite.policies.ts_coverage_policy import (
    combine_diff_coverage_results,
    evaluate_ts_diff_coverage,
    parse_istanbul_v8_json_with_error,
    parse_lcov_records_with_error,
)
from suite.policies.ts_mutation_policy import TS_CODE_SUFFIXES, is_ts_test_file

_IGNORED_TREE_PARTS = (
    frozenset({"node_modules", ".git", "dist", "build", "coverage", "__pycache__", ".venv", "venv"})
    | IGNORED_GENERATED_DIR_PARTS
)
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_COVERAGE_ARTIFACTS: tuple[tuple[str, str], ...] = (
    ("lcov.info", "lcov"),
    ("coverage-final.json", "istanbul"),
)


def _is_symlink_or_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
    except OSError as exc:
        append_diagnostic_log("ts_diff_coverage", f"Falha ao inspecionar lstat de '{path}': {exc}")
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _unavailable_result(min_ratio: float, reason: str = "") -> dict[str, Any]:
    res: dict[str, Any] = {
        "ok": True,
        "available": False,
        "ratio": 1.0,
        "min_ratio": float(min_ratio),
        "covered_lines": 0,
        "total_lines": 0,
        "uncovered_by_file": {},
    }
    if reason:
        res["reason"] = reason
    return res


def _resolve_contained_ts_diff_target(root_res: Path, raw_rel: str) -> tuple[str, Path] | None:
    text = str(raw_rel or "").strip()
    if not text or "\x00" in text:
        return None
    cand = Path(text)
    if cand.is_absolute():
        raw_path = cand
    else:
        rel_clean = text.replace("\\", "/")
        while rel_clean.startswith("./"):
            rel_clean = rel_clean[2:]
        if not rel_clean or ".." in Path(rel_clean).parts:
            return None
        raw_path = root_res / rel_clean

    if raw_path.is_symlink() or (raw_path.exists() and _is_symlink_or_reparse(raw_path)):
        return None
    try:
        resolved = raw_path.resolve(strict=False)
    except OSError as exc:
        append_diagnostic_log("ts_diff_coverage", f"Falha ao resolver alvo TS '{raw_rel}': {exc}")
        return None
    if not resolved.is_relative_to(root_res):
        return None
    if resolved.exists() and not resolved.is_file():
        return None
    if resolved.suffix.lower() not in TS_CODE_SUFFIXES:
        return None
    rel_posix = resolved.relative_to(root_res).as_posix()
    if not rel_posix or rel_posix == ".":
        return None
    if {p.lower() for p in Path(rel_posix).parts} & _IGNORED_TREE_PARTS:
        return None
    if is_ts_test_file(rel_posix) or is_test_code_file(rel_posix) or is_js_ts_tooling_or_declaration_file(rel_posix):
        return None
    return rel_posix, resolved


def _normalize_record_path_to_ws_rel(raw_record_path: str, cov_root: Path, root_res: Path) -> str | None:
    """Normaliza SF:/filePath para caminho relativo POSIX contido em ws_root (fail-closed anti-traversal)."""
    text = str(raw_record_path or "").strip()
    if not text or "\x00" in text:
        return None
    norm_text = text.replace("\\", "/")
    cand = Path(text)

    if cand.is_absolute():
        if ".." in cand.parts:
            return None
        raw_candidates = [cand]
    else:
        rel_clean = norm_text
        while rel_clean.startswith("./"):
            rel_clean = rel_clean[2:]
        if not rel_clean or rel_clean.startswith("/") or ".." in Path(rel_clean).parts:
            return None
        raw_candidates = [cov_root / rel_clean]
        if cov_root != root_res:
            raw_candidates.append(root_res / rel_clean)

    chosen_raw: Path | None = None
    for probe in raw_candidates:
        if probe.is_symlink():
            return None
        if probe.exists():
            if _is_symlink_or_reparse(probe):
                return None
            chosen_raw = probe
            break
    if chosen_raw is None:
        chosen_raw = raw_candidates[0]

    try:
        resolved = chosen_raw.resolve(strict=False)
    except OSError as exc:
        append_diagnostic_log("ts_diff_coverage", f"Falha ao resolver entrada de cobertura '{raw_record_path}': {exc}")
        return None
    if not resolved.is_relative_to(root_res):
        return None
    rel_posix = resolved.relative_to(root_res).as_posix()
    if not rel_posix or rel_posix == "." or ".." in Path(rel_posix).parts:
        return None
    return rel_posix


def _is_safe_regular_artifact(artifact_path: Path, cov_dir: Path, root_res: Path) -> bool:
    if not cov_dir.exists() or _is_symlink_or_reparse(cov_dir):
        return False
    if not artifact_path.exists() or _is_symlink_or_reparse(artifact_path):
        return False
    try:
        cov_dir_res = cov_dir.resolve(strict=True)
        art_res = artifact_path.resolve(strict=True)
        if not cov_dir_res.is_dir() or not cov_dir_res.is_relative_to(root_res):
            return False
        if not art_res.is_relative_to(cov_dir_res) or not art_res.is_relative_to(root_res):
            return False
        return stat.S_ISREG(os.lstat(artifact_path).st_mode)
    except OSError as exc:
        append_diagnostic_log("ts_diff_coverage", f"Artefato de cobertura rejeitado '{artifact_path}': {exc}")
        return False


def _collect_coverage_roots(touched_ts_paths: list[Path], root_res: Path) -> list[Path]:
    roots: dict[str, Path] = {}
    for target_path in touched_ts_paths:
        subproj = find_nearest_ts_subproject_root(target_path, root_res)
        if subproj.is_relative_to(root_res):
            roots[subproj.as_posix()] = subproj
    roots[root_res.as_posix()] = root_res
    return [roots[k] for k in sorted(roots)]


def _merge_parsed_records(
    raw_records: Mapping[str, Mapping[int, int]],
    cov_root: Path,
    root_res: Path,
    merged: dict[str, dict[int, int]],
) -> None:
    for raw_sf, line_hits in raw_records.items():
        if not line_hits:
            continue
        rel_posix = _normalize_record_path_to_ws_rel(raw_sf, cov_root, root_res)
        if rel_posix is None:
            continue
        bucket = merged.setdefault(rel_posix, {})
        for ln, hits in line_hits.items():
            prev = bucket.get(ln, -1)
            if hits > prev:
                bucket[ln] = hits


def measure_ts_diff_coverage(
    ws_root: Path,
    diff_lines_map: Mapping[str, set[int]],
    *,
    min_ratio: float = 0.80,
) -> dict[str, Any]:
    """Mede diff-coverage TS/JS lendo coverage/lcov.info e coverage/coverage-final.json dos subprojetos."""
    root_path = Path(ws_root)
    if not root_path.is_dir():
        return _unavailable_result(min_ratio)
    root_res = root_path.resolve()

    filtered_diff: dict[str, set[int]] = {}
    touched_paths: list[Path] = []
    for raw_rel, raw_lines in (diff_lines_map or {}).items():
        resolved_item = _resolve_contained_ts_diff_target(root_res, str(raw_rel))
        if resolved_item is None:
            continue
        rel_posix, abs_path = resolved_item
        valid_lines = {int(x) for x in (raw_lines or ()) if isinstance(x, int) and not isinstance(x, bool) and x > 0}
        if not valid_lines:
            continue
        filtered_diff.setdefault(rel_posix, set()).update(valid_lines)
        touched_paths.append(abs_path)

    if not filtered_diff:
        return _unavailable_result(min_ratio)

    coverage_roots = _collect_coverage_roots(touched_paths, root_res)
    merged_coverage: dict[str, dict[int, int]] = {}
    found_any_artifact = False
    artifact_errors: list[str] = []

    for cov_root in coverage_roots:
        cov_dir = cov_root / "coverage"
        for filename, kind in _COVERAGE_ARTIFACTS:
            art_path = cov_dir / filename
            if not _is_safe_regular_artifact(art_path, cov_dir, root_res):
                continue
            try:
                raw_text = art_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                msg = f"Falha ao ler '{art_path}': {exc}"
                append_diagnostic_log("ts_diff_coverage", msg)
                artifact_errors.append(msg)
                continue
            found_any_artifact = True
            if kind == "lcov":
                parsed, parse_err = parse_lcov_records_with_error(raw_text)
            else:
                parsed, parse_err = parse_istanbul_v8_json_with_error(raw_text)
            if parse_err:
                msg = f"Artefato de cobertura TS inválido '{art_path}' ({kind}): {parse_err}"
                append_diagnostic_log("ts_diff_coverage", msg)
                artifact_errors.append(msg)
            _merge_parsed_records(parsed, cov_root, root_res, merged_coverage)

    if not found_any_artifact or not merged_coverage:
        reason = "; ".join(artifact_errors)
        if not reason and found_any_artifact:
            reason = "Artefato de cobertura TS sem registros válidos contidos no workspace."
            append_diagnostic_log("ts_diff_coverage", reason)
        return _unavailable_result(min_ratio, reason=reason)

    return evaluate_ts_diff_coverage(filtered_diff, merged_coverage, min_ratio=min_ratio)


__all__ = [
    "combine_diff_coverage_results",
    "measure_ts_diff_coverage",
]

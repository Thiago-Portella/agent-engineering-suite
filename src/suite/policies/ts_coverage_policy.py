# Role: policy
"""Política pura de parsing LCOV/Istanbul-V8 e cálculo de diff-coverage TypeScript e híbrido Python+TS."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

from suite.policies.path_identity_policy import normalize_posix_path


def _sanitize_min_ratio(min_ratio: float) -> float:
    raw = float(min_ratio)
    if not math.isfinite(raw):
        raise ValueError(f"min_ratio deve ser finito, recebido: {min_ratio!r}.")
    return min(1.0, max(0.0, raw))


def _norm_rel(path_str: str) -> str:
    norm = normalize_posix_path(path_str)
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _parse_nonneg_int(token: str) -> int | None:
    stripped = token.strip()
    if not stripped or not stripped.isdigit():
        return None
    return int(stripped)


def _as_positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _as_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and math.isfinite(value) and value >= 0.0:
        return int(value)
    return None


def _decode_json_object_or_reason(raw_text: str) -> tuple[dict[str, Any] | None, str]:
    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        reason = f"json_decode_error:{exc}"
        return None, reason
    if not isinstance(parsed, dict):
        return None, f"unexpected_root_type:{type(parsed).__name__}"
    return parsed, ""


def parse_lcov_records_with_error(raw_text: str) -> tuple[dict[str, dict[int, int]], str]:
    """Parseia registros LCOV (SF:, DA:, end_of_record) retornando também erro quando conteúdo não-vazio é inválido."""
    if not isinstance(raw_text, str):
        return {}, f"unexpected_lcov_type:{type(raw_text).__name__}"
    if not raw_text.strip():
        return {}, ""
    records: dict[str, dict[int, int]] = {}
    current_file: str | None = None
    valid_da_count = 0

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "end_of_record":
            current_file = None
            continue
        if line.startswith("SF:"):
            sf_path = line[3:].strip()
            if sf_path:
                current_file = sf_path
                records.setdefault(current_file, {})
            else:
                current_file = None
            continue
        if current_file is None or not line.startswith("DA:"):
            continue
        parts = line[3:].split(",")
        if len(parts) < 2:
            continue
        lineno = _parse_nonneg_int(parts[0])
        hits = _parse_nonneg_int(parts[1])
        if lineno is None or lineno <= 0 or hits is None:
            continue
        valid_da_count += 1
        file_hits = records[current_file]
        file_hits[lineno] = max(file_hits.get(lineno, 0), hits)

    if not records:
        return {}, "lcov_no_valid_records"
    if valid_da_count == 0:
        return records, "lcov_no_valid_da_records"
    return records, ""


def parse_lcov_records(raw_text: str) -> dict[str, dict[int, int]]:
    """Parseia registros LCOV (SF:, DA:, end_of_record) ignorando linhas malformadas sem falhar."""
    records, _ = parse_lcov_records_with_error(raw_text)
    return records


def parse_istanbul_v8_json_with_error(raw_text: str) -> tuple[dict[str, dict[int, int]], str]:
    """Parseia coverage-final.json (Istanbul/V8) com semântica getLineCoverage (start.line) e motivo de erro."""
    if not isinstance(raw_text, str):
        return {}, f"unexpected_istanbul_type:{type(raw_text).__name__}"
    if not raw_text.strip():
        return {}, ""
    data, decode_err = _decode_json_object_or_reason(raw_text)
    if data is None:
        return {}, decode_err

    records: dict[str, dict[int, int]] = {}
    for file_path, entry in data.items():
        if not isinstance(file_path, str) or not file_path.strip() or not isinstance(entry, dict):
            continue
        stmt_map = entry.get("statementMap")
        counts = entry.get("s")
        l_map = entry.get("l")
        line_hits: dict[int, int] = {}

        if isinstance(stmt_map, dict) and isinstance(counts, dict):
            for stmt_id, loc in stmt_map.items():
                if not isinstance(loc, dict):
                    continue
                raw_count = counts.get(stmt_id) if stmt_id in counts else counts.get(str(stmt_id))
                hits = _as_nonneg_int(raw_count)
                if hits is None:
                    continue
                start_obj = loc.get("start")
                start_line = _as_positive_int(start_obj.get("line")) if isinstance(start_obj, dict) else None
                if start_line is None:
                    continue
                # Semântica oficial Istanbul FileCoverage.getLineCoverage(): apenas start.line recebe hits.
                line_hits[start_line] = max(line_hits.get(start_line, 0), hits)
            if stmt_map and not line_hits:
                continue
        elif isinstance(l_map, dict):
            for raw_ln, raw_count in l_map.items():
                lineno = _parse_nonneg_int(str(raw_ln))
                hits = _as_nonneg_int(raw_count)
                if lineno is not None and lineno > 0 and hits is not None:
                    line_hits[lineno] = max(line_hits.get(lineno, 0), hits)
            if l_map and not line_hits:
                continue
        else:
            continue

        records[file_path.strip()] = line_hits

    if data and not records:
        return {}, "istanbul_no_valid_entries"
    return records, ""


def parse_istanbul_v8_json(raw_text: str) -> dict[str, dict[int, int]]:
    """Parseia coverage-final.json (Istanbul/V8) mapeando cada linha start.line de statement ao máximo de hits."""
    records, _ = parse_istanbul_v8_json_with_error(raw_text)
    return records


def evaluate_ts_diff_coverage(
    diff_lines_by_rel: Mapping[str, set[int]],
    coverage_by_rel: Mapping[str, Mapping[int, int]],
    *,
    min_ratio: float = 0.80,
) -> dict[str, Any]:
    """Calcula diff-coverage TS/JS sobre linhas executáveis do relatório intersectadas com o diff."""
    eff_min = _sanitize_min_ratio(min_ratio)
    norm_diff: dict[str, set[int]] = {}
    for raw_rel, lines in (diff_lines_by_rel or {}).items():
        rel = _norm_rel(str(raw_rel))
        if not rel:
            continue
        valid_lines = {ln for x in (lines or ()) if (ln := _as_positive_int(x)) is not None}
        if valid_lines:
            norm_diff.setdefault(rel, set()).update(valid_lines)

    cov_cf: dict[str, dict[int, int]] = {}
    for raw_rel, line_map in (coverage_by_rel or {}).items():
        rel_cf = _norm_rel(str(raw_rel)).casefold()
        if not rel_cf or not isinstance(line_map, Mapping):
            continue
        bucket = cov_cf.setdefault(rel_cf, {})
        for raw_ln, raw_hits in line_map.items():
            lineno = _as_positive_int(raw_ln)
            hits = _as_nonneg_int(raw_hits)
            if lineno is not None and hits is not None:
                prev = bucket.get(lineno, -1)
                if hits > prev:
                    bucket[lineno] = hits

    total_lines = 0
    covered_lines = 0
    uncovered_by_file: dict[str, list[int]] = {}

    for rel in sorted(norm_diff):
        file_cov = cov_cf.get(rel.casefold())
        if not file_cov:
            continue
        exec_diff = norm_diff[rel] & set(file_cov.keys())
        if not exec_diff:
            continue
        hit_lines = {ln for ln in exec_diff if file_cov[ln] > 0}
        missing = sorted(exec_diff - hit_lines)
        total_lines += len(exec_diff)
        covered_lines += len(hit_lines)
        if missing:
            uncovered_by_file[rel] = missing

    if total_lines == 0:
        return {
            "ok": True,
            "available": False,
            "ratio": 1.0,
            "min_ratio": eff_min,
            "covered_lines": 0,
            "total_lines": 0,
            "uncovered_by_file": {},
        }

    ratio = covered_lines / total_lines
    return {
        "ok": (ratio + 1e-9) >= eff_min,
        "available": True,
        "ratio": ratio,
        "min_ratio": eff_min,
        "covered_lines": covered_lines,
        "total_lines": total_lines,
        "uncovered_by_file": uncovered_by_file,
    }


def _merge_uncovered_maps(
    first: Mapping[str, list[int]] | None,
    second: Mapping[str, list[int]] | None,
) -> dict[str, list[int]]:
    merged: dict[str, set[int]] = {}
    for source in (first or {}, second or {}):
        for rel, lines in source.items():
            norm = _norm_rel(str(rel))
            if not norm:
                continue
            valid = {ln for x in (lines or ()) if (ln := _as_positive_int(x)) is not None}
            if valid:
                merged.setdefault(norm, set()).update(valid)
    return {rel: sorted(merged[rel]) for rel in sorted(merged)}


def combine_diff_coverage_results(
    py_cov: Mapping[str, Any],
    ts_cov: Mapping[str, Any],
    *,
    min_ratio: float = 0.80,
) -> dict[str, Any]:
    """Combina diff-coverage Python + TS em monorepo híbrido exigindo aprovação de ambos quando ativos."""
    eff_min = _sanitize_min_ratio(min_ratio)
    py_res = dict(py_cov or {})
    ts_res = dict(ts_cov or {})
    py_avail = bool(py_res.get("available", False))
    ts_avail = bool(ts_res.get("available", False))
    py_ok = bool(py_res.get("ok", True))
    ts_ok = bool(ts_res.get("ok", True))

    if py_avail and not ts_avail:
        if ts_ok:
            return py_res
        out = dict(py_res)
        out["ok"] = False
        if err := str(ts_res.get("error") or "").strip():
            out["error"] = err
        return out

    if ts_avail and not py_avail:
        if py_ok:
            return ts_res
        out = dict(ts_res)
        out["ok"] = False
        if err := str(py_res.get("error") or "").strip():
            out["error"] = err
        return out

    if not py_avail and not ts_avail:
        combined_ok = py_ok and ts_ok
        errors = [e for e in (str(py_res.get("error") or "").strip(), str(ts_res.get("error") or "").strip()) if e]
        res: dict[str, Any] = {
            "ok": combined_ok,
            "available": False,
            "ratio": 1.0 if combined_ok else 0.0,
            "min_ratio": eff_min,
            "covered_lines": 0,
            "total_lines": 0,
            "uncovered_by_file": {},
        }
        if errors:
            res["error"] = "; ".join(errors)
        return res

    covered = int(py_res.get("covered_lines") or 0) + int(ts_res.get("covered_lines") or 0)
    total = int(py_res.get("total_lines") or 0) + int(ts_res.get("total_lines") or 0)
    ratio = (covered / total) if total > 0 else 1.0
    merged_uncovered = _merge_uncovered_maps(
        py_res.get("uncovered_by_file"),
        ts_res.get("uncovered_by_file"),
    )
    return {
        "ok": py_ok and ts_ok and ((ratio + 1e-9) >= eff_min),
        "available": True,
        "ratio": ratio,
        "min_ratio": eff_min,
        "covered_lines": covered,
        "total_lines": total,
        "uncovered_by_file": merged_uncovered,
    }


__all__ = [
    "combine_diff_coverage_results",
    "evaluate_ts_diff_coverage",
    "parse_istanbul_v8_json",
    "parse_istanbul_v8_json_with_error",
    "parse_lcov_records",
    "parse_lcov_records_with_error",
]

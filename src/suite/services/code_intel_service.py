# Role: service
"""Serviço de inteligência estrutural multi-stack (modos repo_map e blast_radius com cache incremental)."""

from __future__ import annotations

from typing import Any

from suite.adapters.code_intel_cache_adapter import load_or_update_index, read_config_files, workspace_exists
from suite.policies.code_intel_policy import compute_blast_radius, rank_and_format_repo_map

VALID_MODES = frozenset({"repo_map", "blast_radius"})


def _normalize_focus_paths(focus_paths: list[str] | str | None) -> list[str]:
    if focus_paths is None:
        return []
    if isinstance(focus_paths, str):
        return [part.strip() for part in focus_paths.split(",") if part.strip()]
    return [str(part).strip() for part in focus_paths if str(part).strip()]


def run_code_intel(
    workspace: str,
    mode: str = "repo_map",
    focus_paths: list[str] | str | None = None,
    symbol: str = "",
    max_lines: int = 120,
    data_dir: str | None = None,
    file_path: str = "",
    max_refs: int | None = None,
) -> dict[str, Any]:
    """Executa inteligência estrutural somente-leitura no workspace (repo_map ou blast_radius)."""
    norm_mode = str(mode or "").strip().lower()
    if norm_mode not in VALID_MODES:
        return {
            "ok": False,
            "mode": norm_mode,
            "error": f"Modo inválido '{mode}'. Use 'repo_map' ou 'blast_radius'.",
        }
    if not workspace_exists(workspace):
        return {
            "ok": False,
            "mode": norm_mode,
            "error": f"Workspace inexistente ou inacessível: '{workspace}'.",
        }

    target_file = str(file_path or "").strip()
    if norm_mode == "repo_map":
        if isinstance(max_lines, bool):
            return {"ok": False, "mode": norm_mode, "error": "Parâmetro 'max_lines' deve ser inteiro >= 0."}
        try:
            budget = int(max_lines)
        except (TypeError, ValueError):
            return {"ok": False, "mode": norm_mode, "error": "Parâmetro 'max_lines' deve ser inteiro >= 0."}
        if budget < 0:
            return {"ok": False, "mode": norm_mode, "error": "Parâmetro 'max_lines' deve ser >= 0."}
        focus_list = _normalize_focus_paths(focus_paths)
        if target_file and target_file not in focus_list:
            focus_list.append(target_file)
        index = load_or_update_index(workspace, data_dir=data_dir)
        ranked = rank_and_format_repo_map(
            index["entries"],
            focus_paths=focus_list,
            max_lines=budget,
        )
        return {
            "ok": True,
            "mode": norm_mode,
            "text": ranked["text"],
            "line_count": ranked["line_count"],
            "max_lines": budget,
            "total_files": len(index["entries"]),
            "included_files": ranked["included_files"],
            "parsed_files": index["parsed_files"],
            "cached_files": index["cached_files"],
            "cache_hit": index["cache_hit"],
        }

    target_symbol = str(symbol or "").strip()
    if not target_symbol and not target_file:
        return {
            "ok": False,
            "mode": norm_mode,
            "error": "Parâmetro 'symbol' ou 'file_path' é obrigatório no modo 'blast_radius'.",
        }

    refs_limit: int | None = None
    if max_refs is not None:
        if isinstance(max_refs, bool):
            return {"ok": False, "mode": norm_mode, "error": "Parâmetro 'max_refs' deve ser inteiro >= 0."}
        try:
            refs_limit = int(max_refs)
        except (TypeError, ValueError):
            return {"ok": False, "mode": norm_mode, "error": "Parâmetro 'max_refs' deve ser inteiro >= 0."}
        if refs_limit < 0:
            return {"ok": False, "mode": norm_mode, "error": "Parâmetro 'max_refs' deve ser >= 0."}

    index = load_or_update_index(workspace, data_dir=data_dir)
    config_files = read_config_files(index["config_metas"], data_dir=data_dir)
    blast = compute_blast_radius(
        target_symbol,
        index["entries"],
        config_files,
        file_path=target_file,
        max_refs=refs_limit,
    )
    return {
        "ok": True,
        "mode": norm_mode,
        "symbol": blast["symbol"],
        "file_path": blast["file_path"],
        "definitions": blast["definitions"],
        "code_references": blast["code_references"],
        "config_references": blast["config_references"],
        "total_hits": blast["total_hits"],
        "truncated": blast["truncated"],
        "max_refs": refs_limit,
        "parsed_files": index["parsed_files"],
        "cached_files": index["cached_files"],
        "cache_hit": index["cache_hit"],
    }

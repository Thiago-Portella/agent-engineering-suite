# Role: adapter
"""Adaptador de estatísticas de diff Git (--numstat) via run_silent com suporte a worktrees."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.adapters.verify_command_adapter import has_cwd_or_root_decoy, sanitize_env_path, which_without_cwd
from suite.policies.change_impact_policy import is_dirty_tracked_file, parse_git_numstat_changed_lines
from suite.policies.test_rigor_policy import parse_git_diff_added_lines

_MAX_UNTRACKED_BYTES = 2 * 1024 * 1024
_GIT_DIFF_BASE = (
    "git", "-c", "core.quotePath=false", "-c", "diff.mnemonicPrefix=false", "-c", "diff.noprefix=false",
    "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color",
)


def _find_git_root(ws: Path) -> Path | None:
    """Retorna a raiz do repositório ou worktree (.git diretório ou arquivo), ou None fora do Git."""
    for parent in (ws, *ws.parents):
        if (parent / ".git").exists():
            return parent
    return None


def _relative_to_root(resolved_cand: Path, resolved_root: Path) -> str:
    """Retorna caminho POSIX relativo à raiz quando candidato pertence ao repositório, senão vazio."""
    if resolved_cand.is_relative_to(resolved_root):
        return resolved_cand.relative_to(resolved_root).as_posix()
    root_drv, _ = os.path.splitdrive(str(resolved_root))
    cand_drv, _ = os.path.splitdrive(str(resolved_cand))
    if root_drv.lower() != cand_drv.lower():
        return ""
    rel_os = os.path.relpath(str(resolved_cand), str(resolved_root)).replace("\\", "/")
    if not rel_os or rel_os == ".." or rel_os.startswith("../"):
        return ""
    while rel_os.startswith("./"):
        rel_os = rel_os[2:]
    return "" if rel_os == "." else rel_os


def _normalize_target_paths(
    git_root: Path, candidate_files: Sequence[str], *, ws_res: Path | None = None, ws_prefix: str = ""
) -> set[str]:
    """Converte caminhos candidatos (absolutos ou relativos) em caminhos POSIX relativos à raiz Git."""
    resolved_root = git_root.resolve(strict=False)
    targets: set[str] = set()
    pref_cf = ws_prefix.casefold()
    for raw in candidate_files:
        text = str(raw or "").strip()
        if not text: continue
        cand = Path(text)
        if cand.is_absolute():
            if rel := _relative_to_root(cand.resolve(strict=False), resolved_root): targets.add(rel)
            continue
        clean_rel = text.replace("\\", "/")
        while clean_rel.startswith("./"): clean_rel = clean_rel[2:]
        if clean_rel and ".." not in Path(clean_rel).parts:
            if ws_prefix:
                already_pref = clean_rel.startswith(ws_prefix) or (os.name == "nt" and clean_rel.casefold().startswith(pref_cf))
                targets.add(f"{ws_prefix}{clean_rel}" if (ws_res is not None and (ws_res / clean_rel).exists()) or not already_pref else clean_rel)
            else:
                targets.add(clean_rel)
    return targets


def _ws_rel_prefix(ws_res: Path, git_root_res: Path) -> str:
    if ws_res == git_root_res or not ws_res.is_relative_to(git_root_res): return ""
    rel = ws_res.relative_to(git_root_res).as_posix().rstrip("/")
    return f"{rel}/" if rel and rel != "." else ""


def _rebase_stats_to_ws(stats: dict[str, set[int]], ws_prefix: str) -> dict[str, set[int]]:
    if not ws_prefix: return stats
    pref_cf, n_pref, out = ws_prefix.casefold(), len(ws_prefix), {}
    for k, lines in stats.items():
        kn = k.replace("\\", "/")
        if (kn.startswith(ws_prefix) or (os.name == "nt" and kn.casefold().startswith(pref_cf))) and (sub := kn[n_pref:]):
            out[sub] = lines
    return out


def _run_git(exec_fn: Callable[..., Any], argv: list[str], cwd: Path, timeout: float) -> tuple[bool, str]:
    """Executa subcomando Git com observabilidade estruturada e proteção anti-decoy CWD."""
    try:
        if exec_fn is run_silent and argv and argv[0] == "git":
            git_exe = which_without_cwd("git", extra_exclude_dirs=(cwd,))
            if not git_exe and has_cwd_or_root_decoy("git", (cwd,)):
                append_diagnostic_log("git_diff_stats", f"Executável decoy 'git' bloqueado em {cwd}")
                return False, ""
            proc = exec_fn([git_exe or "git", *argv[1:]], cwd=str(cwd), env={**os.environ, "PATH": sanitize_env_path(cwd)}, timeout=timeout)
        else:
            proc = exec_fn(argv, cwd=str(cwd), timeout=timeout)
    except OSError as exc:
        append_diagnostic_log("git_diff_stats", f"Falha OSError em {' '.join(argv)} ({cwd}): {exc}")
        return False, ""
    rc = int(getattr(proc, "returncode", 1))
    if rc != 0:
        err = str(getattr(proc, "stderr", "") or "").strip()
        append_diagnostic_log("git_diff_stats", f"Falha (exit {rc}) em {' '.join(argv)} ({cwd}): {err[:240]}")
        return False, ""
    return True, str(getattr(proc, "stdout", "") or "")


def _list_untracked_files(
    exec_fn: Callable[..., Any], git_root: Path, timeout: float, remaining: Sequence[str] | None = None
) -> list[str]:
    """Consulta git ls-files --others --exclude-standard e retorna caminhos POSIX relativos."""
    argv = ["git", "-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard"]
    if remaining is not None:
        argv.extend(["--", *remaining])
    ok, out = _run_git(exec_fn, argv, git_root, timeout)
    if not ok or not out:
        return []
    found: list[str] = []
    for raw_line in out.splitlines():
        rel = raw_line.replace("\\", "/")
        if not rel.strip():
            continue
        while rel.startswith("./"):
            rel = rel[2:]
        if rel:
            found.append(rel)
    return found


def _count_untracked_file_lines(git_root_res: Path, ws_res: Path, rel_path: str) -> int | None:
    """Conta linhas de arquivo regular contido em ws_res (<=2MB, sem symlink escape), ou None."""
    if ".." in Path(rel_path).parts:
        return None
    cand = git_root_res / rel_path
    try:
        if not cand.exists():
            return None
        resolved = cand.resolve(strict=True)
        if not resolved.is_relative_to(ws_res) or not resolved.is_relative_to(git_root_res):
            return None
        st = resolved.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_UNTRACKED_BYTES:
            return None
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        append_diagnostic_log("git_diff_stats", f"Falha ao ler untracked '{rel_path}': {exc}")
        return None
    return len(text.splitlines())


def _collect_untracked_candidates(
    exec_fn: Callable[..., Any],
    git_root: Path,
    timeout: float,
    target_paths: set[str] | None,
    seen_cf: set[str],
) -> list[str]:
    if target_paths is not None:
        remaining = [p for p in sorted(target_paths) if p.casefold() not in seen_cf]
        if not remaining:
            return []
        rem_cf = {p.casefold() for p in remaining}
        return [p for p in _list_untracked_files(exec_fn, git_root, timeout, remaining) if p.casefold() in rem_cf]
    return [
        p
        for p in _list_untracked_files(exec_fn, git_root, timeout)
        if p.casefold() not in seen_cf and is_dirty_tracked_file(p)
    ]


def measure_changed_lines_by_file(
    workspace: str | Path, candidate_files: Sequence[str] | None = None, *, timeout: float = 5.0, runner: Callable[..., Any] | None = None
) -> dict[str, int]:
    """Mede linhas alteradas (add+del) por arquivo via git diff --numstat e arquivos novos untracked."""
    if not workspace or not (ws := Path(workspace)).is_dir() or (git_root := _find_git_root(ws)) is None:
        return {}
    target_paths: set[str] | None = None
    if candidate_files is not None:
        target_paths = _normalize_target_paths(git_root, candidate_files)
        if not target_paths:
            return {}
    exec_fn = runner or run_silent
    head_cmd = [*_GIT_DIFF_BASE, "--numstat", "HEAD"]
    cached_cmd = [*_GIT_DIFF_BASE, "--cached", "--numstat"]
    ok_head, out_head = _run_git(exec_fn, head_cmd, git_root, timeout)
    if ok_head:
        stats = parse_git_numstat_changed_lines(out_head, target_paths=target_paths) if out_head else {}
    else:
        ok_cached, out_cached = _run_git(exec_fn, cached_cmd, git_root, timeout)
        if not ok_cached:
            return {}
        stats = parse_git_numstat_changed_lines(out_cached, target_paths=target_paths) if out_cached else {}

    seen_cf = {k.casefold() for k in stats}
    untracked_candidates = _collect_untracked_candidates(exec_fn, git_root, timeout, target_paths, seen_cf)
    if untracked_candidates:
        git_root_res, ws_res = git_root.resolve(), ws.resolve()
        for rel_path in sorted(set(untracked_candidates)):
            if rel_path.casefold() in seen_cf:
                continue
            line_count = _count_untracked_file_lines(git_root_res, ws_res, rel_path)
            if line_count is not None:
                stats[rel_path] = line_count
                seen_cf.add(rel_path.casefold())
    return stats


def measure_changed_line_numbers_by_file(
    workspace: str | Path, candidate_files: Sequence[str] | None = None, *, timeout: float = 5.0, runner: Callable[..., Any] | None = None
) -> dict[str, set[int]]:
    """Mede números de linha adicionados/modificados por arquivo via git diff -U0 e arquivos untracked."""
    if not workspace or not (ws := Path(workspace)).is_dir() or (git_root := _find_git_root(ws)) is None:
        return {}
    git_root_res, ws_res = git_root.resolve(), ws.resolve()
    ws_prefix = _ws_rel_prefix(ws_res, git_root_res)
    target_paths: set[str] | None = None
    if candidate_files is not None:
        target_paths = _normalize_target_paths(git_root, candidate_files, ws_res=ws_res, ws_prefix=ws_prefix)
        if not target_paths: return {}
    exec_fn = runner or run_silent
    ok_head, out_head = _run_git(exec_fn, [*_GIT_DIFF_BASE, "-U0", "HEAD"], git_root, timeout)
    if ok_head:
        stats = parse_git_diff_added_lines(out_head, target_paths=target_paths) if out_head else {}
    else:
        ok_cached, out_cached = _run_git(exec_fn, [*_GIT_DIFF_BASE, "--cached", "-U0"], git_root, timeout)
        if not ok_cached: return {}
        stats = parse_git_diff_added_lines(out_cached, target_paths=target_paths) if out_cached else {}
    seen_cf = {k.casefold() for k in stats}
    for rel_path in sorted(set(_collect_untracked_candidates(exec_fn, git_root, timeout, target_paths, seen_cf))):
        if rel_path.casefold() in seen_cf: continue
        line_count = _count_untracked_file_lines(git_root_res, ws_res, rel_path)
        if line_count is not None and line_count > 0:
            stats[rel_path] = set(range(1, line_count + 1))
            seen_cf.add(rel_path.casefold())
    return _rebase_stats_to_ws(stats, ws_prefix)


__all__ = ["measure_changed_line_numbers_by_file", "measure_changed_lines_by_file", "run_silent"]

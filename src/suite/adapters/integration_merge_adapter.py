# Role: adapter
"""Adaptador fail-closed de certificação em 2 níveis na Integração no Topo (merge limpo vs wiring/conflito)."""

from __future__ import annotations

import hashlib, os
from pathlib import Path
from typing import Any, Callable

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, SchemaDowngradeError
from suite.adapters.repo_root_adapter import canonicalize_fs_path, find_git_toplevel_fast, is_secondary_git_worktree, read_git_ref_fast, resolve_touched_repo_root
from suite.adapters.silent_subprocess_adapter import run_silent, run_silent_bytes
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.agent_gate_policy import compute_files_snapshot_digest, missing_or_stale_reviews
from suite.policies.change_impact_policy import is_dirty_tracked_file, relativize_to_workspace
from suite.policies.code_hygiene_policy import is_test_code_file
from suite.policies.spec_wave_policy import evaluate_two_level_integration_reviews, normalize_spec_branch

GitRunner = Callable[..., Any]
_GIT_TIMEOUT_SEC, _MAX_FIRST_PARENT_WALK = 15.0, 64
_IN_PROGRESS_REFS: tuple[str, ...] = ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")
_ALLOWED_COMMIT_SYNC_PATHS: frozenset[str] = frozenset({".agents/project.sql", "readme.md"})
_ALLOWED_WORKING_TREE_PATHS: frozenset[str] = _ALLOWED_COMMIT_SYNC_PATHS | frozenset({".agents/project.db", ".agents/project.db-wal", ".agents/project.db-shm"})

def _find_secondary_wt_root(path_str: str) -> str:
    if not path_str or not is_secondary_git_worktree(path_str): return ""
    if (top := find_git_toplevel_fast(path_str)) and is_secondary_git_worktree(top): return canonicalize_fs_path(top)
    cur = Path(os.path.abspath(os.path.expanduser(path_str)))
    cur = cur.parent if cur.is_file() else cur
    return canonicalize_fs_path(next((p for p in (cur, *cur.parents) if (p / ".worktree_root").is_file() or (p / ".git").is_file()), cur))

def resolve_active_worktree_root(ws_canon: str, repo_root: str, touched: list[str] | None = None, *, touched_root: str | None = None) -> str:
    """Resolve a raiz ativa (worktree secundário ou cross-repo) preservando main_repo_root em repos comuns."""
    if touched_root: return _find_secondary_wt_root(touched_root) or touched_root
    if touched:
        if t_root := resolve_touched_repo_root(touched, ws_canon, repo_root): return _find_secondary_wt_root(t_root) or t_root
        non_empty = [str(p).strip() for p in touched if str(p or "").strip()]
        if non_empty and all(Path(p).is_absolute() for p in non_empty):
            wt_roots = {_find_secondary_wt_root(p) for p in non_empty}
            if len(wt_roots) == 1 and "" not in wt_roots: return next(iter(wt_roots))
    return _find_secondary_wt_root(ws_canon) or repo_root or ws_canon

def _run_git(argv: list[str], cwd: str | Path, runner: GitRunner, *, input_text: str | None = None) -> Any:
    kw: dict[str, Any] = {"cwd": str(cwd), "env": {**os.environ, "GIT_TERMINAL_PROMPT": "0"}, "timeout": _GIT_TIMEOUT_SEC}
    if input_text is not None: kw["input_text"] = input_text
    try: return runner(["git", *argv], **kw)
    except OSError as exc: append_diagnostic_log("integration_merge", f"Erro ao executar git {argv[:2]} em '{cwd}': {exc}"); return None
def _is_hex_sha(value: str) -> bool: return len(value) == 40 and all(ch in "0123456789abcdefABCDEF" for ch in value)
def _norm_git_rel(raw: str) -> str:
    rel = raw.strip().replace("\\", "/")
    while rel.startswith("./"): rel = rel[2:]
    return rel
def _in_rel_set(rel: str, rel_set: set[str], rel_cf: set[str]) -> bool: return rel in rel_set or (os.name == "nt" and rel.casefold() in rel_cf)
def _to_crlf_if_text(data: bytes) -> bytes: return data if b"\x00" in data else data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
def _read_worktree_head_fast(cwd: str | Path) -> str:
    if not (git_file := Path(cwd) / ".git").is_file(): return ""
    try:
        if not (line := git_file.read_text(encoding="utf-8", errors="ignore").strip()).lower().startswith("gitdir:"): return ""
        gdir = Path(line[7:].strip())
        gdir = gdir if gdir.is_absolute() else (Path(cwd) / gdir).resolve(strict=False)
        raw = (gdir / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
        if _is_hex_sha(raw): return raw.lower()
        if raw.startswith("ref: refs/") and ".." not in raw:
            common = gdir.parent.parent if gdir.parent.name.lower() == "worktrees" else gdir
            ref_file = common / Path(*raw[5:].strip().split("/"))
            if ref_file.is_file() and _is_hex_sha(sha := ref_file.read_text(encoding="utf-8", errors="ignore").strip()): return sha.lower()
    except OSError as exc: append_diagnostic_log("integration_merge", f"Falha ao ler HEAD rápido do worktree '{cwd}': {exc}")
    return ""
def _git_sha(rev: str, cwd: str | Path, runner: GitRunner) -> str:
    if runner is run_silent and not os.environ.get("GIT_DIR"):
        if (fast := read_git_ref_fast(cwd, rev)) and _is_hex_sha(fast): return fast.lower()
        if rev == "HEAD" and (wt_fast := _read_worktree_head_fast(cwd)): return wt_fast
    proc = _run_git(["rev-parse", "--verify", rev], cwd, runner)
    return sha if _is_hex_sha(sha := proc.stdout.strip().lower() if (proc is not None and proc.returncode == 0) else "") else ""
def _read_git_blobs(repo_root: str, rev: str, rel_paths: list[str], runner: GitRunner) -> dict[str, bytes] | None:
    if not (uniq := list(dict.fromkeys(rel_paths))): return {}
    if runner is run_silent:
        try: proc = run_silent_bytes(["git", "cat-file", "--batch"], cwd=repo_root, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, input_bytes="".join(f"{rev}:{r}\n" for r in uniq).encode("utf-8"), timeout=_GIT_TIMEOUT_SEC)
        except OSError as exc: append_diagnostic_log("integration_merge", f"Falha em git cat-file --batch ({rev[:12]}): {exc}"); return None
        if proc.returncode != 0: append_diagnostic_log("integration_merge", f"git cat-file --batch retornou {proc.returncode} em '{repo_root}'."); return None
        buf, pos, blobs = proc.stdout, 0, {}
        for rel in uniq:
            if (nl := buf.find(b"\n", pos)) < 0: return None
            parts, pos = buf[pos:nl].decode("utf-8", errors="replace").strip().split(), nl + 1
            if len(parts) != 3 or parts[1] != "blob" or not parts[2].isdigit() or pos + (size := int(parts[2])) > len(buf): return None
            blobs[rel], pos = buf[pos : pos + size], pos + size + (1 if buf[pos + size : pos + size + 1] == b"\n" else 0)
        return blobs
    blobs = {}
    for rel in uniq:
        if (proc := _run_git(["show", f"{rev}:{rel}"], repo_root, runner)) is None or proc.returncode != 0: return None
        blobs[rel] = proc.stdout if isinstance(proc.stdout, bytes) else str(proc.stdout).encode("utf-8")
    return blobs
def _relativize_with_bases(raw_path: str, bases: list[str]) -> str | None:
    if not Path(raw_path).is_absolute():
        return None if (not (rel := _norm_git_rel(raw_path)) or rel.startswith("/") or ".." in rel.split("/")) else rel
    norm_full = _norm_git_rel(str(Path(raw_path).resolve(strict=False)))
    for base in bases:
        cand = _norm_git_rel(relativize_to_workspace(norm_full, base))
        if cand and cand.casefold() != norm_full.casefold() and not Path(cand).is_absolute() and ":" not in cand and ".." not in cand.split("/"): return cand
    return None
def _map_child_touched_files(cstate: dict[str, Any], child: dict[str, Any], repo_root: str, diff_rels: set[str] | None = None) -> list[tuple[str, str]] | None:
    bases = [canonicalize_fs_path(b) for b in dict.fromkeys((str(cstate.get("repo_root") or "").strip(), str(child.get("workspace_path") or "").strip(), repo_root)) if b]
    raw_items, seen = [], set()
    for raw_p in cstate.get("touched_files") or []:
        if not (txt := str(raw_p or "").strip()) or (nk := str(Path(txt).resolve(strict=False))) in seen: continue
        seen.add(nk)
        raw_items.append((nk, _relativize_with_bases(txt, bases) or ((top := _find_secondary_wt_root(txt)) and _relativize_with_bases(txt, [top])) or None))
    if diff_rels and any(rel is None for _, rel in raw_items):
        prefixes = {h[0] for nk, rel in raw_items if rel is None for p_k in [nk.replace("\\", "/")] for h in [[p_k[: -(len(d) + 1)] for d in diff_rels if p_k.casefold().endswith("/" + d.casefold()) and len(p_k) > len(d) + 1]] if len(h) == 1}
        if len(prefixes) == 1:
            inf = [canonicalize_fs_path(next(iter(prefixes)))]
            raw_items = [(nk, rel if rel is not None else _relativize_with_bases(nk, inf)) for nk, rel in raw_items]
    mapped: list[tuple[str, str]] = []
    for nk, rel in raw_items:
        if rel is None:
            if is_dirty_tracked_file(nk): return None
        elif is_dirty_tracked_file(rel): mapped.append((nk, rel))
    return mapped
def _match_blobs_digest(mapped: list[tuple[str, str]], blobs: dict[str, bytes], verified_dig: str, repo_root: str) -> list[tuple[str, str]] | None:
    for fn in (lambda b: b, _to_crlf_if_text):
        cands = [(k, hashlib.sha256(fn(blobs[rel])).hexdigest()) for k, rel in mapped]
        if compute_files_snapshot_digest(cands) == verified_dig: return cands
    eol_entries: list[tuple[str, str]] = []
    for k, rel in mapped:
        raw_b, crlf_b, chosen = blobs[rel], _to_crlf_if_text(blobs[rel]), blobs[rel]
        for fp in (Path(k), Path(repo_root) / rel):
            if not fp.is_file(): continue
            try: disk_b = fp.read_bytes()
            except OSError as exc: append_diagnostic_log("integration_merge", f"Falha ao inspecionar EOL em '{fp}': {exc}"); continue
            if disk_b in (raw_b, crlf_b): chosen = disk_b; break
        eol_entries.append((k, hashlib.sha256(chosen).hexdigest()))
    return eol_entries if compute_files_snapshot_digest(eol_entries) == verified_dig else None
def _verify_child_blobs_digest(repo_root: str, child: dict[str, Any], cstate: dict[str, Any], child_head: str, child_diff: dict[str, tuple[str, str]] | None, runner: GitRunner, *, require_diff: bool = True) -> bool:
    if require_diff and child_diff is None:
        append_diagnostic_log("integration_merge", f"Diff ausente ao validar blobs de {child_head[:12]} (fail-closed)."); return False
    if (mapped := _map_child_touched_files(cstate, child, repo_root, set(child_diff) if child_diff is not None else None)) is None: return False
    if child_diff is not None:
        t_rels, t_cf = {rel for _, rel in mapped}, {rel.casefold() for _, rel in mapped}
        for d_rel in child_diff:
            if d_rel.lower() not in _ALLOWED_COMMIT_SYNC_PATHS and is_dirty_tracked_file(d_rel) and not _in_rel_set(d_rel, t_rels, t_cf):
                append_diagnostic_log("integration_merge", f"Arquivo '{d_rel}' no commit {child_head[:12]} fora de touched_files aprovado."); return False
    verified_dig = str(cstate.get("last_verified_digest") or "").strip()
    if not mapped:
        if verified_dig != compute_files_snapshot_digest([]): return False
        matched: list[tuple[str, str]] = []
    else:
        if (blobs := _read_git_blobs(repo_root, child_head, [rel for _, rel in mapped], runner)) is None: return False
        if (matched := _match_blobs_digest(mapped, blobs, verified_dig, repo_root)) is None:
            append_diagnostic_log("integration_merge", f"Blobs Git de {child_head[:12]} divergem de last_verified_digest."); return False
    prod_entries = [(k, h) for (_, rel), (k, h) in zip(mapped, matched) if not is_test_code_file(rel)]
    return not missing_or_stale_reviews(cstate.get("verdicts") or {}, verified_dig, current_prod_digest=(compute_files_snapshot_digest(prod_entries) if prod_entries else ""))
def _extract_topo_tracked_rels(repo_root: str, topo_state: dict[str, Any]) -> tuple[set[str], bool]:
    bases, rels = [canonicalize_fs_path(b) for b in dict.fromkeys((repo_root, str(topo_state.get("repo_root") or "").strip())) if b], set()
    for raw_p in topo_state.get("touched_files") or []:
        if not (txt := str(raw_p or "").strip()): continue
        if (rel := _relativize_with_bases(txt, bases)) is None:
            if is_dirty_tracked_file(txt): return rels, True
        elif rel.lower() not in _ALLOWED_WORKING_TREE_PATHS and is_dirty_tracked_file(rel): rels.add(rel)
    return rels, False
def _build_result(*, has_children: bool, all_approved: bool, clean_merge: bool, has_wiring: bool, verify_ok: bool, child_count: int, approved_children: int) -> dict[str, Any]:
    dec = evaluate_two_level_integration_reviews(has_child_sub_orchestrators=has_children, all_children_approved=all_approved, clean_merge_verified=clean_merge, has_new_wiring_or_conflict_edits=has_wiring, integration_verify_valid=verify_ok)
    return {"skip_topo_reviews": bool(dec["skip_topo_reviews"]), "reason": str(dec["reason"]), "child_count": int(child_count), "approved_children": int(approved_children), "clean_merge_verified": bool(clean_merge), "has_new_wiring_or_conflict_edits": bool(has_wiring)}
def _check_child_project_audits(repo_root: str, active_spec: str, spec_digest: str, sec_digest: str) -> bool:
    if not ProjectDbCoreAdapter.has_project_store(repo_root):
        if not active_spec: return True
        append_diagnostic_log("integration_merge", f"Sem .agents/project.db para auditar spec '{active_spec}' em '{repo_root}'."); return False
    try:
        if active_spec:
            rows = ProjectDbCoreAdapter.execute_readonly_query(repo_root, "SELECT reviewer_role, verdict, files_digest FROM review_audits WHERE spec_id = ? ORDER BY id DESC", params=(active_spec,), limit=100).get("rows") or []
            latest: dict[str, dict[str, Any]] = {}
            for r in rows:
                if (rk := str(r.get("reviewer_role") or "").strip().lower()) and rk not in latest: latest[rk] = r
            sp = latest.get("spec-reviewer")
            if not sp or str(sp.get("verdict") or "").strip().upper() != "APPROVED" or str(sp.get("files_digest") or "") != spec_digest: return False
            if (sc := latest.get("security-reviewer")) is not None: return str(sc.get("verdict") or "").strip().upper() == "APPROVED" and str(sc.get("files_digest") or "") == sec_digest
            sc_null = ProjectDbCoreAdapter.execute_readonly_query(repo_root, "SELECT verdict FROM review_audits WHERE spec_id IS NULL AND reviewer_role = 'security-reviewer' AND files_digest = ? ORDER BY id DESC", params=(sec_digest,), limit=1).get("rows") or []
            return bool(sc_null) and str(sc_null[0].get("verdict") or "").strip().upper() == "APPROVED"
        if not spec_digest or not sec_digest: return False
        rows = ProjectDbCoreAdapter.execute_readonly_query(repo_root, "SELECT reviewer_role, verdict FROM review_audits WHERE (reviewer_role = 'spec-reviewer' AND files_digest = ?) OR (reviewer_role = 'security-reviewer' AND files_digest = ?) ORDER BY id DESC", params=(spec_digest, sec_digest), limit=100).get("rows") or []
        latest_d: dict[str, str] = {}
        for r in rows:
            if (rk := str(r.get("reviewer_role") or "").strip().lower()) and rk not in latest_d: latest_d[rk] = str(r.get("verdict") or "").strip().upper()
        return latest_d.get("spec-reviewer") == "APPROVED" and latest_d.get("security-reviewer") == "APPROVED"
    except (SchemaDowngradeError, ValueError, OSError) as exc:
        append_diagnostic_log("integration_merge", f"Falha ao consultar review_audits da spec '{active_spec}': {exc}"); return False
def _is_child_approved(child: dict[str, Any], repo_root: str, vstore: VerificationStoreAdapter) -> bool:
    if not (child_id := str(child.get("root_session_id") or child.get("conversation_id") or "").strip()): return False
    cstate = vstore.get_tree_state(child_id)
    verified_dig, raw_mut = str(cstate.get("last_verified_digest") or "").strip(), cstate.get("last_verified_mutants_survived", 0)
    if bool(cstate.get("dirty_code", False)) or not verified_dig or isinstance(raw_mut, bool) or int(raw_mut) != 0 or not (bool(cstate.get("last_verified_static_passed", False)) and bool(cstate.get("last_verified_smoke_passed", False))): return False
    repo_canon, c_repo, c_ws = canonicalize_fs_path(repo_root), str(cstate.get("repo_root") or "").strip(), str(child.get("workspace_path") or "").strip()
    wt_hint = next((d for d in (c_repo, c_ws) if d and canonicalize_fs_path(d) != repo_canon), "")
    ws_base = canonicalize_fs_path(wt_hint or c_ws or c_repo) if (wt_hint or c_ws or c_repo) else None
    candidates = list(dict.fromkeys(p for p in (cstate.get("touched_files") or []) if is_dirty_tracked_file(relativize_to_workspace(p, ws_base)) and Path(p).is_file()))
    if candidates or (wt_hint and Path(wt_hint).is_dir()):
        _, cur_dig = vstore.compute_candidate_entries_and_digest(candidates, workspace=wt_hint or c_ws or None)
        if cur_dig != verified_dig: return False
        prod_cands = [p for p in candidates if not is_test_code_file(relativize_to_workspace(p, ws_base))]
        prod_dig = vstore.compute_candidate_entries_and_digest(prod_cands, workspace=wt_hint or c_ws or None)[1] if prod_cands else ""
    else: cur_dig, prod_dig = verified_dig, ""
    verdicts = cstate.get("verdicts") or {}
    sp_rec, sc_rec = verdicts.get("spec-reviewer") or {}, verdicts.get("security-reviewer") or {}
    if not prod_dig and not candidates and str(sc_rec.get("verdict") or "").upper() == "APPROVED" and sc_rec.get("prod_files_digest"): prod_dig = str(sc_rec["prod_files_digest"])
    if missing_or_stale_reviews(verdicts, cur_dig, current_prod_digest=prod_dig): return False
    sp_cid, sc_cid = str(sp_rec.get("reviewer_conv_id") or "").strip(), str(sc_rec.get("reviewer_conv_id") or "").strip()
    if not sp_cid or not sc_cid or sp_cid == sc_cid or child_id in {sp_cid, sc_cid}: return False
    return _check_child_project_audits(repo_root, str(child.get("active_spec_id") or cstate.get("active_spec_id") or "").strip(), str(sp_rec.get("files_digest") or ""), str(sc_rec.get("files_digest") or ""))
def _inspect_working_tree(cwd: str | Path, runner: GitRunner) -> tuple[bool, bool, bool]:
    if (proc := _run_git(["status", "--porcelain", "-z", "-uall"], cwd, runner)) is None or proc.returncode != 0:
        append_diagnostic_log("integration_merge", f"git status falhou em '{cwd}': {getattr(proc, 'stderr', '').strip()}"); return False, False, False
    tokens, idx, has_unmerged, has_dirty = proc.stdout.split("\x00"), 0, False, False
    while idx < len(tokens):
        if not (entry := tokens[idx]): idx += 1; continue
        idx += 1
        if len(entry) < 4 or entry[2] != " ": return False, False, False
        xy, paths = entry[:2], [entry[3:]]
        if "R" in xy or "C" in xy:
            if idx < len(tokens) and tokens[idx]: paths.append(tokens[idx])
            idx += 1
        if "U" in xy or xy in {"AA", "DD"}: has_unmerged = True
        elif any(_norm_git_rel(p).lower() not in _ALLOWED_WORKING_TREE_PATHS for p in paths): has_dirty = True
    return True, has_unmerged, has_dirty
def _git_diff_raw_batch(repo_root: str, pairs: list[tuple[str, str]], runner: GitRunner) -> dict[str, dict[str, tuple[str, str]]] | None:
    if not pairs: return {}
    if (proc := _run_git(["diff-tree", "-r", "--raw", "--no-renames", "--no-abbrev", "-z", "--stdin"], repo_root, runner, input_text="".join(f"{t} {b}\n" for t, b in pairs))) is None or proc.returncode != 0:
        append_diagnostic_log("integration_merge", f"git diff-tree falhou em '{repo_root}': {getattr(proc, 'stderr', '').strip()}"); return None
    result: dict[str, dict[str, tuple[str, str]]] = {t.lower(): {} for t, _ in pairs}
    tokens, idx, current = proc.stdout.split("\x00"), 0, ""
    while idx < len(tokens):
        if not (tok := tokens[idx]): idx += 1; continue
        if tok.startswith(":"):
            if not current or idx + 1 >= len(tokens) or len(parts := tok.lstrip(":").split()) < 5: return None
            rel, idx = _norm_git_rel(tokens[idx + 1]), idx + 2
            if rel.lower() not in _ALLOWED_COMMIT_SYNC_PATHS: result[current][rel] = (parts[1], parts[3].lower())
        elif _is_hex_sha(tok.strip()): current, idx = tok.strip().lower(), idx + 1; result.setdefault(current, {})
        else: return None
    return result
def _all_ancestors(repo_root: str, child_heads: list[str], topo_head: str, runner: GitRunner) -> bool:
    return all((a := _run_git(["merge-base", "--is-ancestor", sha, topo_head], repo_root, runner)) is not None and a.returncode == 0 for sha in dict.fromkeys(child_heads))
def _list_local_branches(repo_root: str, runner: GitRunner) -> list[tuple[str, str]]:
    proc = _run_git(["for-each-ref", "--format=%(objectname)\t%(refname:short)", "refs/heads"], repo_root, runner)
    return [] if (proc is None or proc.returncode != 0) else [(s.lower(), n.strip()) for ln in proc.stdout.splitlines() if "\t" in ln for s, n in [ln.strip().split("\t", 1)] if _is_hex_sha(s) and n.strip()]
def _collect_walk_merged_candidates(repo_root: str, topo_head: str, runner: GitRunner) -> list[str]:
    if (walk := _run_git(["rev-list", "--first-parent", "--parents", "-n", str(_MAX_FIRST_PARENT_WALK), topo_head], repo_root, runner)) is None or walk.returncode != 0: return []
    cands = [p for ln in walk.stdout.splitlines() if len(t := ln.strip().lower().split()) >= 3 and _is_hex_sha(t[0]) for p in t[2:] if _is_hex_sha(p)]
    return list(dict.fromkeys(cands))
def _resolve_child_heads(repo_root: str, topo_head: str, child_pairs: list[tuple[dict[str, Any], dict[str, Any]]], runner: GitRunner, *, check_ancestor: bool) -> list[str] | None:
    repo_canon, heads, branches_cache, walk_cands = canonicalize_fs_path(repo_root), [], None, None
    for child, cstate in child_pairs:
        c_ws, c_repo, c_branch = str(child.get("workspace_path") or "").strip(), str(cstate.get("repo_root") or "").strip(), str(child.get("branch") or "").strip()
        c_spec, sha = str(child.get("active_spec_id") or cstate.get("active_spec_id") or "").strip(), ""
        live_wt = next((d for d in (c_repo, c_ws) if d and Path(d).is_dir() and canonicalize_fs_path(d) != repo_canon and (Path(d) / ".git").exists()), "")
        if live_wt:
            wt_ok, wt_unmerged, wt_dirty = _inspect_working_tree(live_wt, runner)
            if not wt_ok or wt_unmerged or wt_dirty: return None
            sha = _git_sha("HEAD", live_wt, runner)
        elif c_branch or c_spec:
            try: sha = _git_sha(f"refs/heads/{normalize_spec_branch(c_spec or 'spec', custom_branch=c_branch or None)}", repo_root, runner)
            except ValueError as exc: append_diagnostic_log("integration_merge", f"Branch inválida ('{c_branch or c_spec}'): {exc}"); return None
        if not sha and not live_wt and not c_branch:
            if c_spec:
                branches_cache = _list_local_branches(repo_root, runner) if branches_cache is None else branches_cache
                if len(m := list(dict.fromkeys(s for s, n in branches_cache if n.casefold() == c_spec.casefold() or n.casefold().endswith("/" + c_spec.casefold())))) == 1: sha = m[0]
            if not sha:
                walk_cands = _collect_walk_merged_candidates(repo_root, topo_head, runner) if walk_cands is None else walk_cands
                if len(hits := [s for s in walk_cands if s not in heads and _verify_child_blobs_digest(repo_root, child, cstate, s, None, runner, require_diff=False)]) == 1: sha = hits[0]
        if not sha: return None
        heads.append(sha)
    return None if (len(child_pairs) >= 2 and len(set(heads)) != len(child_pairs)) or (check_ancestor and not _all_ancestors(repo_root, heads, topo_head, runner)) else heads
def _verify_merge_blobs(repo_root: str, topo_head: str, child_pairs: list[tuple[dict[str, Any], dict[str, Any]]], child_heads: list[str], topo_state: dict[str, Any], runner: GitRunner) -> tuple[bool, bool]:
    if (walk := _run_git(["rev-list", "--first-parent", "--parents", "-n", str(_MAX_FIRST_PARENT_WALK), topo_head], repo_root, runner)) is None or walk.returncode != 0: return False, False
    topo_tracked, topo_unmapped = _extract_topo_tracked_rels(repo_root, topo_state)
    child_set, covered, pre_base, ff_reached = set(child_heads), set(), None, False
    for raw_line in walk.stdout.splitlines():
        if not (toks := raw_line.strip().lower().split()) or not _is_hex_sha(toks[0]): continue
        commit, parents = toks[0], toks[1:]
        if commit in child_set:
            covered.add(commit)
            if covered == child_set:
                # Filho único em fast-forward falha fechado em len(base_targets) < 2 (exige --no-ff para provar pre_base).
                ff_reached = True; break
            continue
        if len(parents) >= 2:
            p1, merged = parents[0], parents[1:]
            if any(mp not in child_set for mp in merged): return (True, True) if _all_ancestors(repo_root, child_heads, topo_head, runner) else (False, False)
            covered.update(merged)
            if p1 in child_set:
                covered.add(p1)
                if covered == child_set: ff_reached = True; break
            elif covered == child_set: pre_base = p1; break
            continue
        if not parents: break
        if (c_diff := _git_diff_raw_batch(repo_root, [(commit, parents[0])], runner)) is None: return False, False
        if c_diff.get(commit): return (True, True) if _all_ancestors(repo_root, child_heads, topo_head, runner) else (False, False)
    if covered != child_set: return False, False
    base_targets = list(dict.fromkeys(child_heads)) if ff_reached else list(dict.fromkeys([pre_base or "", *child_heads]))
    if len(base_targets) < 2 or any(not _is_hex_sha(t) for t in base_targets): return False, False
    if (mb := _run_git(["merge-base", "--octopus", *base_targets], repo_root, runner)) is None or mb.returncode != 0 or not _is_hex_sha(common_base := mb.stdout.strip().lower()): return False, False
    if common_base in child_set or common_base == topo_head: return False, False
    if (batch := _git_diff_raw_batch(repo_root, [(t, common_base) for t in dict.fromkeys([topo_head, *child_heads])], runner)) is None: return False, False
    if any(not _verify_child_blobs_digest(repo_root, c, st, ch, batch[ch], runner) for (c, st), ch in zip(child_pairs, child_heads)): return False, False
    head_diff, child_diffs = batch[topo_head], [batch[ch] for ch in dict.fromkeys(child_heads)]
    if not (all_paths := set(head_diff).union(*child_diffs)): return False, False
    for path in sorted(all_paths):
        mods = [cd[path] for cd in child_diffs if path in cd]
        if not mods or path not in head_diff or any(m != head_diff[path] for m in mods): return True, True
    child_union = set().union(*child_diffs)
    return True, (topo_unmapped or any(not _in_rel_set(t, child_union, {p.casefold() for p in child_union}) for t in topo_tracked))
def _has_in_progress_op(repo_root: str, runner: GitRunner) -> bool | None:
    if runner is run_silent and not os.environ.get("GIT_DIR") and (git_dir := Path(repo_root) / ".git").is_dir():
        return any((git_dir / r).is_file() for r in _IN_PROGRESS_REFS) or (git_dir / "rebase-merge").is_dir() or (git_dir / "rebase-apply").is_dir()
    for ref in _IN_PROGRESS_REFS:
        if (proc := _run_git(["rev-parse", "--verify", "-q", ref], repo_root, runner)) is None: return None
        if proc.returncode == 0 and proc.stdout.strip(): return True
    return False
def _verify_git_clean_merge(repo_root: str, child_pairs: list[tuple[dict[str, Any], dict[str, Any]]], topo_state: dict[str, Any], runner: GitRunner) -> tuple[bool, bool]:
    if not repo_root or not Path(repo_root).is_dir() or not (topo_head := _git_sha("HEAD", repo_root, runner)) or (in_prog := _has_in_progress_op(repo_root, runner)) is None: return False, False
    if in_prog: return False, True
    st_ok, has_unmerged, has_dirty = _inspect_working_tree(repo_root, runner)
    if not st_ok or has_unmerged: return False, has_unmerged
    if (child_heads := _resolve_child_heads(repo_root, topo_head, child_pairs, runner, check_ancestor=has_dirty)) is None: return False, has_dirty
    return (True, True) if has_dirty else _verify_merge_blobs(repo_root, topo_head, child_pairs, child_heads, topo_state, runner)

def assess_topo_integration_merge(repo_root: str, root_session_id: str, store: PresenceStoreAdapter, *, integration_verify_valid: bool, runner: GitRunner = run_silent) -> dict[str, Any]:
    """Avalia fail-closed se a Integração no Topo é merge limpo de filhos APPROVED sem wiring novo."""
    clean_root, verify_ok = str(root_session_id or "").strip(), integration_verify_valid is True
    resolved_root = store.get_root_session_id(clean_root) if clean_root else ""
    is_sub = bool(clean_root) and bool(store.get_parent_root_id(clean_root) or store.get_parent_root_id(resolved_root))
    children = [] if (not clean_root or is_sub) else PresenceGraphAdapter(store).list_child_sub_orchestrators(resolved_root)
    if not children: return _build_result(has_children=False, all_approved=False, clean_merge=False, has_wiring=False, verify_ok=verify_ok, child_count=0, approved_children=0)
    vstore = VerificationStoreAdapter(store)
    approved = sum(1 for child in children if _is_child_approved(child, repo_root, vstore))
    child_pairs = [(c, vstore.get_tree_state(str(c.get("root_session_id") or c.get("conversation_id") or "").strip())) for c in children]
    clean_merge, has_wiring = _verify_git_clean_merge(repo_root, child_pairs, vstore.get_tree_state(resolved_root), runner) if approved == len(children) else (False, False)
    return _build_result(has_children=True, all_approved=(approved == len(children)), clean_merge=clean_merge, has_wiring=has_wiring, verify_ok=verify_ok, child_count=len(children), approved_children=approved)

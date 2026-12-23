# Role: policy
"""Política pura de ondas paralelas de specs, dependências acíclicas, globs disjuntos e certificação em 2 níveis."""

from __future__ import annotations

import fnmatch
import json
import re
from typing import Any

DEFAULT_MAX_PARALLEL_SPECS: int = 2
HARD_MAX_PARALLEL_SPECS: int = 3
SPEC_BRANCH_PREFIX: str = "feat/"

_SPEC_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_WILDCARD_CHARS = frozenset("*?[]")


def validate_max_parallel_specs(value: Any) -> int:
    """Valida teto de paralelismo de specs (padrão 2 quando None; exige int estrito em 1..3)."""
    if value is None:
        return DEFAULT_MAX_PARALLEL_SPECS
    if type(value) is not int or value < 1 or value > HARD_MAX_PARALLEL_SPECS:
        raise ValueError(f"max_parallel_specs inválido: {value!r}. Exigido int estrito em [1, {HARD_MAX_PARALLEL_SPECS}].")
    return value


def _iter_spec_wave_arg_dicts(tool_input: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(tool_input, dict):
        return []
    dicts: list[dict[str, Any]] = [tool_input]
    for key in ("Args", "args"):
        raw = tool_input.get(key)
        if isinstance(raw, dict):
            dicts.append(raw)
        elif isinstance(raw, str) and (clean := raw.strip()):
            try:
                parsed = json.loads(clean)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                dicts.append(parsed)
    return dicts


def compute_spec_wave_slot_count(tool_input: dict[str, Any] | None) -> int:
    """Calcula slots exatos de sub_orchestrator_wf (1..HARD_MAX_PARALLEL_SPECS), evitando slots zumbis."""
    sources = _iter_spec_wave_arg_dicts(tool_input)
    for src in sources:
        specs = src.get("specs")
        if isinstance(specs, (list, tuple)) and len(specs) > 0:
            return min(len(specs), HARD_MAX_PARALLEL_SPECS)
    for src in sources:
        raw_max = src.get("max_parallel_specs")
        if type(raw_max) is int:
            return max(1, min(raw_max, HARD_MAX_PARALLEL_SPECS))
    return DEFAULT_MAX_PARALLEL_SPECS


def _validate_spec_id(spec_id: Any) -> str:
    if not isinstance(spec_id, str) or not _SPEC_ID_RE.fullmatch(spec_id):
        raise ValueError(f"spec_id inválido: {spec_id!r}.")
    if ".." in spec_id or spec_id.startswith((".", "-")) or spec_id.endswith((".", ".lock")):
        raise ValueError(f"spec_id inseguro para ref Git: {spec_id!r}.")
    return spec_id


def _validate_safe_branch(branch: Any) -> str:
    if not isinstance(branch, str) or not _BRANCH_NAME_RE.fullmatch(branch) or branch.upper() == "HEAD":
        raise ValueError(f"Nome de branch inválido: {branch!r}.")
    if ".." in branch or "//" in branch or branch.startswith(("/", "-", ".")) or branch.endswith(("/", ".")):
        raise ValueError(f"Nome de branch inseguro: {branch!r}.")
    if any(not s or s.startswith(".") or s.endswith((".", ".lock")) for s in branch.split("/")):
        raise ValueError(f"Segmento de branch inseguro: {branch!r}.")
    return branch


def normalize_spec_branch(spec_id: str, custom_branch: str | None = None) -> str:
    """Valida spec_id e retorna 'feat/<spec_id>' ou valida custom_branch seguro."""
    safe_id = _validate_spec_id(spec_id)
    return _validate_safe_branch(f"{SPEC_BRANCH_PREFIX}{safe_id}" if custom_branch is None else custom_branch)


def detect_spec_dependency_cycles(edges: dict[str, list[str] | tuple[str, ...]]) -> list[str]:
    """Detecta nós pertencentes a ciclos direcionados via Tarjan iterativo, retornando-os ordenados."""
    if not isinstance(edges, dict):
        raise ValueError("edges deve ser um dicionário de dependências.")
    nodes, adj = set(), {}
    for src, targets in edges.items():
        if not isinstance(src, str) or not src.strip() or not isinstance(targets, (list, tuple, set, frozenset)):
            raise ValueError(f"Entrada inválida em edges para '{src!r}'.")
        if not all(isinstance(dep, str) and dep.strip() for dep in targets):
            raise ValueError(f"Dependência inválida em '{src}'.")
        clean = sorted(set(targets))
        nodes.add(src)
        nodes.update(clean)
        adj[src] = clean
    for node in nodes:
        adj.setdefault(node, [])

    idx_c, indices, low, on_stack, stack, cycles = 0, {}, {}, set(), [], set()
    for start in sorted(nodes):
        if start in indices:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = low[start] = idx_c
        idx_c += 1
        stack.append(start)
        on_stack.add(start)
        while call_stack:
            v, ni = call_stack[-1]
            if ni < len(adj[v]):
                call_stack[-1], w = (v, ni + 1), adj[v][ni]
                if w not in indices:
                    indices[w] = low[w] = idx_c
                    idx_c += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack:
                    low[v] = min(low[v], indices[w])
                continue
            call_stack.pop()
            if call_stack:
                low[call_stack[-1][0]] = min(low[call_stack[-1][0]], low[v])
            if low[v] == indices[v]:
                scc: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.remove(w)
                    scc.append(w)
                    if w == v:
                        break
                if len(scc) > 1 or v in adj[v]:
                    cycles.update(scc)
    return sorted(cycles)


def _normalize_target_pattern(raw: Any) -> tuple[str, list[str]]:
    if not isinstance(raw, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f"Glob/caminho alvo inválido: {raw!r}.")
    posix = re.sub(r"/+", "/", raw.strip().replace("\\", "/"))
    while posix.startswith("./"):
        posix = posix[2:]
    posix = posix.rstrip("/") if len(posix) > 1 else posix
    if not posix or posix.startswith("/") or ":" in posix:
        raise ValueError(f"Glob/caminho alvo relativo inválido: {raw!r}.")
    if posix == ".":
        return ".", []
    segs: list[str] = []
    for part in posix.split("/"):
        if part in ("", ".."):
            raise ValueError(f"Glob/caminho alvo inseguro: {raw!r}.")
        if part != "." and not (segs and part.casefold() == "**" and segs[-1] == "**"):
            segs.append(part.casefold())
    return (".", []) if not segs else (posix, segs)


def _segments_may_overlap(s1: str, s2: str) -> bool:
    w1, w2 = any(c in _WILDCARD_CHARS for c in s1), any(c in _WILDCARD_CHARS for c in s2)
    if not w1 and not w2:
        return s1 == s2
    if not w1 or not w2:
        return fnmatch.fnmatchcase(s1, s2) if not w1 else fnmatch.fnmatchcase(s2, s1)
    p1, p2 = s1[: min(i for i, c in enumerate(s1) if c in _WILDCARD_CHARS)], s2[: min(i for i, c in enumerate(s2) if c in _WILDCARD_CHARS)]
    if not (p1.startswith(p2) or p2.startswith(p1)):
        return False
    x1, x2 = s1[max(i for i, c in enumerate(s1) if c in _WILDCARD_CHARS) + 1 :], s2[max(i for i, c in enumerate(s2) if c in _WILDCARD_CHARS) + 1 :]
    return x1.endswith(x2) or x2.endswith(x1)


def _globs_intersect(a: list[str], b: list[str]) -> bool:
    na, nb = len(a), len(b)
    dp = [[False] * (nb + 1) for _ in range(na + 1)]
    dp[na][nb] = True
    for i in range(na, -1, -1):
        for j in range(nb, -1, -1):
            if i == na and j == nb:
                continue
            ok = (i < na and a[i] == "**" and (dp[i + 1][j] or (j < nb and dp[i][j + 1]))) or (
                j < nb and b[j] == "**" and (dp[i][j + 1] or (i < na and dp[i + 1][j]))
            )
            if not ok and i < na and j < nb and a[i] != "**" and b[j] != "**" and _segments_may_overlap(a[i], b[j]):
                ok = dp[i + 1][j + 1]
            dp[i][j] = ok
    return dp[0][0]


def _patterns_conflict(p1: tuple[str, list[str]], p2: tuple[str, list[str]]) -> bool:
    _, s1 = p1
    _, s2 = p2
    # Expande subárvore em ambos os padrões (incluindo diretórios com wildcards como 'src/mod_*' sem '/**').
    return _globs_intersect([*s1, "**"], s2) or _globs_intersect(s1, [*s2, "**"])


def _extract_spec_prompt(item: dict[str, Any], spec_id: str) -> str:
    if item.get("prompt") is not None:
        if not isinstance(item["prompt"], str):
            raise ValueError(f"prompt da spec '{spec_id}' deve ser string.")
        return item["prompt"].strip()
    parts: list[str] = []
    for key in ("title", "goal", "instructions"):
        val = item.get(key)
        if val is not None and not isinstance(val, str):
            raise ValueError(f"{key} da spec '{spec_id}' deve ser string.")
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    return " — ".join(parts)


def validate_spec_wave_plan(
    specs: list[dict[str, Any]],
    *,
    max_parallel_specs: int = DEFAULT_MAX_PARALLEL_SPECS,
    completed_specs: set[str] | frozenset[str] = frozenset(),
    db_dependencies: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Valida fail-closed uma onda de specs paralelas (teto, ciclos, deps, globs) e normaliza o plano."""
    max_par = validate_max_parallel_specs(max_parallel_specs)
    if not isinstance(specs, list) or not specs or len(specs) > max_par:
        raise ValueError(f"specs deve ser lista não vazia com no máximo {max_par} itens.")
    if isinstance(completed_specs, (str, bytes)) or not isinstance(completed_specs, (set, frozenset, list, tuple)) or not all(isinstance(s, str) for s in completed_specs):
        raise ValueError("completed_specs deve ser conjunto/lista de spec_ids.")
    completed_set = frozenset(completed_specs)
    edges: dict[str, list[str]] = {}
    if db_dependencies is not None:
        if not isinstance(db_dependencies, dict) or not all(isinstance(v, (list, tuple)) for v in db_dependencies.values()):
            raise ValueError("db_dependencies deve mapear spec_id para lista/tupla de dependências.")
        edges = {k: list(v) for k, v in db_dependencies.items()}

    normalized, parsed_globs, seen_ids, seen_branches = [], [], set(), set()
    for idx, item in enumerate(specs):
        if not isinstance(item, dict):
            raise ValueError(f"Item specs[{idx}] deve ser um dicionário.")
        sid = _validate_spec_id(item.get("spec_id"))
        if sid in seen_ids or sid in completed_set:
            raise ValueError(f"Spec '{sid}' duplicada ou já concluída.")
        seen_ids.add(sid)
        branch = normalize_spec_branch(sid, item.get("branch"))
        if (bkey := branch.casefold()) in seen_branches:
            raise ValueError(f"Branch duplicada na onda: '{branch}'.")
        seen_branches.add(bkey)
        raw_deps = item.get("depends_on_specs")
        if raw_deps is not None:
            if not isinstance(raw_deps, (list, tuple)) or not all(isinstance(d, str) and d.strip() for d in raw_deps):
                raise ValueError(f"depends_on_specs inválido na spec '{sid}'.")
            edges[sid] = list(dict.fromkeys([*edges.get(sid, []), *raw_deps]))
        else:
            edges.setdefault(sid, [])
        raw_pats: list[Any] = []
        for field in ("target_globs", "target_paths"):
            vals = item.get(field)
            if vals is not None and not isinstance(vals, (list, tuple)):
                raise ValueError(f"{field} da spec '{sid}' deve ser lista/tupla.")
            if vals:
                raw_pats.extend(vals)
        pats = [_normalize_target_pattern(p) for p in raw_pats]
        if pats:
            parsed_globs.append((sid, pats))
        normalized.append({"spec_id": sid, "branch": branch, "prompt": _extract_spec_prompt(item, sid), "target_globs": list(dict.fromkeys(p[0] for p in pats))})

    if cycle_nodes := detect_spec_dependency_cycles(edges):
        raise ValueError(f"Ciclo detectado em dependências de specs: {', '.join(cycle_nodes)}.")
    for spec in normalized:
        for dep in edges.get(spec["spec_id"], []):
            if dep in seen_ids or dep not in completed_set:
                raise ValueError(f"Dependência não satisfeita ou intra-onda para '{spec['spec_id']}': '{dep}'.")
    for i, (sid_a, pats_a) in enumerate(parsed_globs):
        for sid_b, pats_b in parsed_globs[i + 1 :]:
            if any(_patterns_conflict(pa, pb) for pa in pats_a for pb in pats_b):
                raise ValueError(f"Conflito de target_globs entre '{sid_a}' e '{sid_b}'.")
    return {"ok": True, "max_parallel_specs": max_par, "specs": normalized, "spec_ids": [s["spec_id"] for s in normalized], "branches": [s["branch"] for s in normalized]}


def evaluate_two_level_integration_reviews(
    *,
    has_child_sub_orchestrators: bool,
    all_children_approved: bool,
    clean_merge_verified: bool,
    has_new_wiring_or_conflict_edits: bool,
    integration_verify_valid: bool,
) -> dict[str, Any]:
    """Avalia fail-closed se o Chat de Topo pode dispensar revisões cegas duplicadas na integração."""
    for ok, reason in (
        (has_child_sub_orchestrators is True, "no_child_sub_orchestrators"),
        (all_children_approved is True, "unapproved_child_sub_orchestrators"),
        (clean_merge_verified is True, "merge_not_verified_clean"),
        (has_new_wiring_or_conflict_edits is False, "new_wiring_or_conflict_edits_detected"),
        (integration_verify_valid is True, "integration_verify_not_valid"),
    ):
        if not ok:
            return {"skip_topo_reviews": False, "reason": reason}
    return {"skip_topo_reviews": True, "reason": "clean_merge_of_approved_sub_orchestrators"}

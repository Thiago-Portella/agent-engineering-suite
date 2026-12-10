# Role: adapter
"""Adaptador de varredura de módulos no disco e leitura de artefatos legados de projetos."""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from pathlib import Path
from typing import Any

from suite.policies.project_sql_policy import VALID_MODULE_ROLES

_LOGGER = logging.getLogger(__name__)
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache"})
_ROLE_RE = re.compile(r"^\s*(?:#|//)\s*Role:\s*([a-zA-Z_]+)", re.IGNORECASE)
_FLAT_SPEC_RE = re.compile(r"^([A-Za-z0-9_.-]+)-(proposal|behaviour|behavior|tech)\.md$", re.IGNORECASE)
_DECISION_ID_RE = re.compile(r"\b(DEC-\d+[A-Za-z0-9_-]*)\b", re.IGNORECASE)
_DECIDED_BULLET_RE = re.compile(r"^\s*[-*]\s*\*\*Decided(?:\s*\(([^)]+)\))?[:\s*]*\*\*\s*(.*)$", re.IGNORECASE)
_ARCH_ROW_RE = re.compile(r"^\|\s*([^|]+?)\s*\|\s*`([^`]+)`\s*\|\s*`?([^|`]+?)`?\s*\|\s*([^|]+?)\s*\|$")
_VISION_CANDIDATES = ("docs/VISAO_E_DESIGN.md", "docs/VISION.md", "PRD.md")
_PROTECTED_PREFIXES = ("src/", "tools/", "tests/", "mud/", "bin/", "agents/", "skills/", "rules/", "assets/")
_PROTECTED_FILES = frozenset({"README.md", "LICENSE", "plugin.json", "hooks.json", "mcp_config.json"})
_ALLOWED_RETIRE_PATHS = frozenset({"specs", "docs/ARCHITECTURE.md", ".agents/context", ".oac.json", *_VISION_CANDIDATES})
_STATUS_MAP = {"accepted": "completed", "done": "completed", "completed": "completed", "active": "active", "in_progress": "active", "archived": "archived", "draft": "draft"}


def _read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="latin-1")
def _read_json_safe(path: Path) -> Any:
    try:
        return json.loads(_read_text_safe(path))
    except ValueError as exc:
        _LOGGER.warning("JSON legado inválido em %s: %s", path, exc)
        return None
def _is_safe_file(path: Path, root: Path) -> bool:
    return not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(root)
def _extract_role(lines: list[str]) -> str:
    return next((m.group(1).lower() for ln in lines[:8] if (m := _ROLE_RE.match(ln)) and m.group(1).lower() in VALID_MODULE_ROLES), "service")
def _iter_disk_files(root: Path) -> list[Path]:
    found: dict[str, Path] = {}
    if (root / "src").is_dir():
        for folder in ("src", "tools"):
            base = root / folder
            for item in (base.rglob("*.py") if base.is_dir() else ()):
                if not any(part in _SKIP_DIRS for part in item.relative_to(root).parts) and _is_safe_file(item, root):
                    found[item.relative_to(root).as_posix()] = item
    if (mud_dir := root / "mud").is_dir():
        for pattern in ("aiye/*.int", "areas/aiye/*.int", "testes_aiye/*.int", "mud_telnet_teste.int", "test_suite.int", "test_cacador.int"):
            for item in mud_dir.glob(pattern):
                if _is_safe_file(item, root):
                    found[item.relative_to(root).as_posix()] = item
    return [found[key] for key in sorted(found)]
def scan_disk_modules(workspace: str | Path) -> list[dict[str, Any]]:
    """Varre módulos reais no disco em múltiplas stacks e devolve papel e contagem de linhas."""
    root = Path(workspace).resolve()
    return [] if not root.is_dir() else [{"path": p.relative_to(root).as_posix(), "role": _extract_role(lines), "line_count": len(lines)} for p in _iter_disk_files(root) if (lines := _read_text_safe(p).splitlines()) is not None]
def _slugify(text: str, limit: int = 36) -> str:
    return re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()).strip("-")[:limit] or "item"
def _extract_title(text: str, fallback: str) -> str:
    return next((ln.lstrip()[2:].strip() for ln in text.splitlines() if ln.lstrip().startswith("# ")), fallback)


def _parse_vision_doc(root: Path) -> tuple[list[dict[str, Any]], str | None]:
    for rel in _VISION_CANDIDATES:
        candidate = root / rel
        if not _is_safe_file(candidate, root):
            continue
        text = _read_text_safe(candidate)
        doc_title, items = _extract_title(text, candidate.stem), []
        section, sec_title, body_buf = "core", doc_title, []
        for line in text.splitlines():
            if heading := re.match(r"^(#{2,3})\s+(.+)$", line.strip()):
                if body_buf:
                    items.append({"id": f"vis-{len(items) + 1:03d}-{_slugify(sec_title, 20)}", "milestone": "vision", "domain": section, "title": sec_title, "description": "\n".join(body_buf).strip()[:600], "status": "planned"})
                    body_buf = []
                sec_title, section = heading.group(2).strip(), _slugify(heading.group(2).strip(), 24)
            elif line.strip():
                body_buf.append(line.strip())
        if body_buf or not items:
            items.append({"id": f"vis-{len(items) + 1:03d}-{_slugify(sec_title, 20)}", "milestone": "vision", "domain": section, "title": sec_title, "description": "\n".join(body_buf).strip()[:600] or doc_title, "status": "planned"})
        return items, rel
    return [], None

def _parse_criteria(spec_id: str, behaviour_text: str) -> list[dict[str, Any]]:
    criteria: list[dict[str, Any]] = []
    for chunk in re.split(r"(?m)^(?=#{3,4}\s+)", behaviour_text):
        lines = [ln.strip() for ln in chunk.splitlines() if ln.strip()]
        if not lines:
            continue
        head = re.sub(r"^#{3,4}\s+", "", lines[0])
        if not (lines[0].startswith("###") or any(k in chunk for k in ("Given", "When", "Then", "Dado", "Quando", "Então"))) or head.lower().startswith("exemplos concretos"):
            continue
        gwt = [ln for ln in lines[1:] if any(tok in ln for tok in ("Given", "When", "Then", "Dado", "Quando", "Então")) or ln.startswith("- ")]
        body = f"{head}\n" + "\n".join(gwt[:10]) if gwt else head
        criteria.append({"id": f"{spec_id}-ac-{len(criteria) + 1:02d}", "spec_id": spec_id, "given_when_then": body.strip()[:800], "status": "pending"})
    return criteria

def _parse_decided_lines(text: str, prefix: str, seen: set[str]) -> list[dict[str, Any]]:
    decisions: list[dict[str, Any]] = []
    for line in text.splitlines():
        id_match, dec_match = _DECISION_ID_RE.search(line), _DECIDED_BULLET_RE.match(line)
        if not id_match and not dec_match:
            continue
        if id_match:
            dec_id, clean = id_match.group(1).upper(), re.sub(r"^[\s#*-]+", "", line).strip()
            title, rationale = clean[:120], clean[:500]
        else:
            title = (dec_match.group(1) or dec_match.group(2) or line).strip(" :*-")[:120]
            dec_id, rationale = f"{prefix}-{_slugify(title, 28)}", line.strip(" -*")[:500]
        if dec_id not in seen:
            seen.add(dec_id)
            decisions.append({"id": dec_id, "title": title or dec_id, "rationale": rationale, "status": "decided", "approved_by_human": True})
    return decisions

def _parse_specs_dir(root: Path, seen_dec: set[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    specs_dir = root / "specs"
    if specs_dir.is_symlink() or not specs_dir.is_dir():
        return [], [], [], []
    grouped: dict[str, dict[str, Path]] = {}
    for entry in sorted(specs_dir.iterdir()):
        if entry.is_symlink():
            continue
        if entry.is_dir():
            parts = {k: entry / f"{k}.md" for k in ("proposal", "behaviour", "tech") if _is_safe_file(entry / f"{k}.md", root)}
            if "behaviour" not in parts and _is_safe_file(entry / "behavior.md", root):
                parts["behaviour"] = entry / "behavior.md"
            if parts:
                grouped[entry.name] = parts
        elif entry.is_file() and (match := _FLAT_SPEC_RE.match(entry.name)):
            grouped.setdefault(match.group(1), {})["behaviour" if match.group(2).lower().startswith("behav") else match.group(2).lower()] = entry
    specs, criteria, decisions = [], [], []
    for spec_id, files in sorted(grouped.items()):
        prop_txt, beh_txt, tech_txt = (_read_text_safe(files[k]) if k in files else "" for k in ("proposal", "behaviour", "tech"))
        st_match = re.search(r"\*\*Status:\*\*\s*([A-Za-z_ -]+)", prop_txt, re.IGNORECASE)
        raw_status = st_match.group(1).strip().lower().split()[0] if st_match else "draft"
        specs.append({"id": spec_id, "title": _extract_title(prop_txt or beh_txt or tech_txt, spec_id), "proposal": prop_txt.strip()[:2000], "tech_notes": tech_txt.strip()[:2000], "status": _STATUS_MAP.get(raw_status, "draft")})
        if beh_txt:
            criteria.extend(_parse_criteria(spec_id, beh_txt))
        decisions.extend(_parse_decided_lines(f"{prop_txt}\n{tech_txt}", f"spec-{spec_id}", seen_dec))
    return specs, criteria, decisions, ["specs"]

def _parse_architecture(root: Path, seen_dec: set[str]) -> tuple[dict[str, str], list[dict[str, Any]], list[str]]:
    arch = root / "docs" / "ARCHITECTURE.md"
    if not _is_safe_file(arch, root):
        return {}, [], []
    text = _read_text_safe(arch)
    return {m.group(2).strip(): f"{m.group(1).strip()}: {m.group(4).strip()}" for ln in text.splitlines() if (m := _ARCH_ROW_RE.match(ln.strip()))}, _parse_decided_lines(text, "arch", seen_dec), ["docs/ARCHITECTURE.md"]

def _parse_context_dir(root: Path, seen_dec: set[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    ctx_dir = root / ".agents" / "context"
    decisions, notes, legacy = [], [], []
    if not ctx_dir.is_symlink() and ctx_dir.is_dir():
        legacy.append(".agents/context")
        kind_map = {"project-intelligence.md": ("intelligence", "high"), "living-notes.md": ("pitfall", "medium"), "navigation.md": ("convention", "medium")}
        for md in sorted(ctx_dir.glob("*.md")):
            if not _is_safe_file(md, root):
                continue
            text = _read_text_safe(md)
            decisions.extend(_parse_decided_lines(text, f"ctx-{md.stem}", seen_dec))
            kind, prio = kind_map.get(md.name.lower(), ("pattern", "medium"))
            if md.name.lower() != "decisions-log.md" and text.strip():
                notes.append({"id": f"legacy-{_slugify(md.stem, 28)}", "kind": kind, "priority": prio, "topic": _extract_title(text, md.stem), "body": text.strip()[:2500]})
    if _is_safe_file(root / ".oac.json", root):
        legacy.append(".oac.json")
    return decisions, notes, legacy

def _parse_legacy_tasks(root: Path) -> dict[str, list[dict[str, Any]]]:
    tasks_dir = root / ".tmp" / "tasks"
    if tasks_dir.is_symlink() or not tasks_dir.is_dir():
        return {}
    by_feature: dict[str, list[dict[str, Any]]] = {}
    for entry in sorted(tasks_dir.iterdir()):
        if entry.is_symlink() or not entry.is_dir() or not entry.resolve().is_relative_to(root):
            continue
        bundle = entry / "tasks.json"
        raw = _read_json_safe(bundle) if _is_safe_file(bundle, root) else None
        seq = raw if isinstance(raw, list) else (raw.get("subtasks") if isinstance(raw, dict) else [])
        items = [it for it in (seq or []) if isinstance(it, dict)] or [it for sub in sorted(entry.glob("subtask_*.json")) if _is_safe_file(sub, root) and isinstance(it := _read_json_safe(sub), dict)]
        if items:
            by_feature[entry.name] = items
    return by_feature

def _has_link_or_junction(path: str | Path) -> bool:
    return os.path.islink(p := str(path)) or bool(getattr(os.path, "isjunction", lambda _p: False)(p))
def _has_link_in_prefix(root: str, norm: str) -> bool:
    cur = root
    for part in norm.split("/"):
        if _has_link_or_junction(cur := os.path.join(cur, part)):
            return True
    return False

def _remove_safe_dir_tree(target: str) -> bool:
    for dirpath, dirnames, _ in os.walk(target, topdown=True, followlinks=False):
        if _has_link_or_junction(dirpath) or any(_has_link_or_junction(os.path.join(dirpath, d)) for d in dirnames):
            return False
    for dirpath, dirnames, filenames in os.walk(target, topdown=False, followlinks=False):
        if _has_link_or_junction(dirpath) or any(_has_link_or_junction(os.path.join(dirpath, d)) for d in dirnames):
            return False
        for fname in filenames:
            os.unlink(os.path.join(dirpath, fname))
        for dname in dirnames:
            os.rmdir(os.path.join(dirpath, dname))
    os.rmdir(target)
    return True

def retire_legacy_paths(workspace: str | Path, legacy_paths: list[str]) -> list[str]:
    """Remove apenas caminhos legados explícitos dentro do workspace, sem seguir symlinks ou junctions."""
    root, retired = os.path.realpath(os.path.expanduser(str(workspace))), []
    for rel in legacy_paths:
        norm = re.sub(r"^(?:\./)+", "", rel.replace("\\", "/").strip())
        if not norm or norm.startswith("/") or ".." in norm.split("/") or norm in _PROTECTED_FILES or any(norm.startswith(p) for p in _PROTECTED_PREFIXES) or norm not in _ALLOWED_RETIRE_PATHS:
            continue
        target = os.path.abspath(os.path.join(root, norm))
        real_target = os.path.realpath(target)
        if _has_link_in_prefix(root, norm) or os.path.commonpath([root, target]) != root or target == root or os.path.commonpath([root, real_target]) != root or real_target == root:
            continue
        if os.path.isfile(target):
            os.unlink(target)
            retired.append(rel)
        elif os.path.isdir(target) and _remove_safe_dir_tree(target):
            retired.append(rel)
    return retired

def collect_legacy_project_artifacts(workspace: str | Path) -> dict[str, Any]:
    """Lê artefatos legados (visão, specs, arquitetura, contexto MVI e tarefas) sem modificar o disco."""
    root = Path(workspace).resolve()
    ws_name = root.name or "project"
    if not root.is_dir():
        return {"workspace_name": ws_name, "vision_items": [], "specs": [], "acceptance_criteria": [], "module_summaries": {}, "decisions": [], "knowledge_notes": [], "legacy_tasks": {}, "legacy_paths": []}
    seen_dec: set[str] = set()
    vision_items, vision_path = _parse_vision_doc(root)
    specs, criteria, spec_dec, spec_legacy = _parse_specs_dir(root, seen_dec)
    summaries, arch_dec, arch_legacy = _parse_architecture(root, seen_dec)
    ctx_dec, notes, ctx_legacy = _parse_context_dir(root, seen_dec)
    raw_legacy = [*spec_legacy, *arch_legacy, *ctx_legacy, *([vision_path] if vision_path else [])]
    legacy_paths = [rel for rel in sorted(set(raw_legacy)) if rel not in _PROTECTED_FILES and not any(rel.startswith(p) for p in _PROTECTED_PREFIXES)]
    return {"workspace_name": ws_name, "vision_items": vision_items, "specs": specs, "acceptance_criteria": criteria, "module_summaries": summaries, "decisions": [*arch_dec, *ctx_dec, *spec_dec], "knowledge_notes": notes, "legacy_tasks": _parse_legacy_tasks(root), "legacy_paths": legacy_paths}

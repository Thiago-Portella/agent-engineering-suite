# Role: service
"""Serviço de orquestração do banco estruturado de projeto (.agents/project.db e .agents/project.sql)."""

from __future__ import annotations

import json
import os
from typing import Any

from suite.adapters.module_scanner_adapter import normalize_project_roots, scan_disk_modules
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.project_db_write_adapter import ProjectDbWriteAdapter
from suite.adapters.project_legacy_scanner_adapter import (
    collect_legacy_project_artifacts,
    retire_legacy_paths,
)
from suite.adapters.repo_root_adapter import is_secondary_git_worktree, resolve_project_store_root
from suite.adapters.review_verification_adapter import (
    upsert_criterion_atomic,
    upsert_spec_with_vision_links,
)
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.adapters.verification_state_adapter import read_git_head_sha
from suite.policies.sensitive_path_policy import normalize_sensitive_paths
from suite.services.task_workspace_service import save_feature_tasks

_CORE = ProjectDbCoreAdapter()
_WRITER = ProjectDbWriteAdapter(_CORE)


def project_init(
    workspace: str = ".",
    *,
    name: str = "",
    stack: str = "",
    verify_cmd: str = "",
    summary: str = "",
    source_roots: list[str] | str | None = None,
    test_roots: list[str] | str | None = None,
    sensitive_paths: list[str] | str | None = None,
    rebuild_from_sql: bool = False,
) -> dict[str, Any]:
    """Inicializa ou reconstrói .agents/project.db, grava metadados e exporta .agents/project.sql."""
    norm_source = normalize_project_roots(source_roots, "source_roots") if source_roots is not None else None
    norm_test = normalize_project_roots(test_roots, "test_roots") if test_roots is not None else None
    norm_sensitive = normalize_sensitive_paths(sensitive_paths) if sensitive_paths is not None else None
    db_path = _CORE.ensure_db(workspace, force_rebuild_from_sql=bool(rebuild_from_sql), prefer_canonical=True)
    updated_meta: dict[str, str] = {}
    wrote = False
    exported = False
    try:
        for key, val in (("name", name), ("stack", stack), ("verify_cmd", verify_cmd), ("summary", summary)):
            cleaned = str(val).strip()
            if cleaned:
                _WRITER.upsert_meta(workspace, key, cleaned, export=False)
                wrote = True
                updated_meta[key] = cleaned
        for key, items in (("source_roots", norm_source), ("test_roots", norm_test), ("sensitive_paths", norm_sensitive)):
            if items is not None:
                serialized = json.dumps(items, ensure_ascii=False)
                _WRITER.upsert_meta(workspace, key, serialized, export=False)
                wrote = True
                updated_meta[key] = serialized
        sql_path = _CORE.export_deterministic_sql(workspace)
        exported = True
    finally:
        if wrote and not exported:
            _CORE.export_deterministic_sql(workspace)
    integrity = _CORE.check_integrity(workspace)
    deferred = _CORE.is_sql_export_deferred(workspace)
    result: dict[str, Any] = {
        "ok": bool(integrity["ok"]),
        "db_path": str(db_path),
        "sql_path": "" if deferred else str(sql_path),
        "rebuilt_from_sql": bool(rebuild_from_sql),
        "meta_updated": updated_meta,
        "integrity": integrity,
    }
    if deferred:
        result["sql_deferred"] = True
    return result


def project_query(
    workspace: str = ".",
    *,
    sql: str = "",
    params: list[Any] | tuple[Any, ...] | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Executa consulta SQL estritamente somente-leitura contra .agents/project.db."""
    return _CORE.execute_readonly_query(workspace, sql, params=tuple(params or ()), limit=limit)


def project_upsert_vision(
    workspace: str = ".", *, item_id: str = "", milestone: str = "", domain: str = "", title: str = "", description: str = "", status: str = "planned"
) -> dict[str, Any]:
    """Cria ou atualiza um item de visão/roadmap em vision_items."""
    return _WRITER.upsert_vision(workspace, item_id=item_id, milestone=milestone, domain=domain, title=title, description=description, status=status)


def project_upsert_spec(
    workspace: str = ".", *, spec_id: str = "", title: str = "", milestone: str = "", scope_kind: str = "user_facing", domain_scope: str = "", vision_item_ids: list[str] | None = None, depends_on_specs: list[str] | None = None, proposal: str = "", tech_notes: str = "", rejected_alternatives: list[str] | str = "[]", status: str = "draft"
) -> dict[str, Any]:
    """Cria ou atualiza atomicamente uma especificação formal em specs, domain_scope, spec_vision_links e spec_dependencies."""
    return upsert_spec_with_vision_links(
        workspace,
        spec_id=spec_id,
        title=title,
        milestone=milestone,
        scope_kind=scope_kind,
        domain_scope=domain_scope,
        vision_item_ids=vision_item_ids,
        depends_on_specs=depends_on_specs,
        proposal=proposal,
        tech_notes=tech_notes,
        rejected_alternatives=rejected_alternatives,
        status=status,
    )


def project_upsert_criterion(
    workspace: str = ".", *, criterion_id: str = "", spec_id: str = "", given_when_then: str = "", status: str = "pending", entry_point: str = "", e2e_evidence: str = "", vision_item_id: str | None = None, allow_oversized_decision_id: str = ""
) -> dict[str, Any]:
    """Cria ou atualiza atomicamente um critério em acceptance_criteria respeitando o limite de coesão por Spec."""
    return upsert_criterion_atomic(
        workspace,
        criterion_id=criterion_id,
        spec_id=spec_id,
        given_when_then=given_when_then,
        status=status,
        entry_point=entry_point,
        e2e_evidence=e2e_evidence,
        vision_item_id=vision_item_id,
        allow_oversized_decision_id=allow_oversized_decision_id,
    )


def project_record_decision(
    workspace: str = ".", *, decision_id: str = "", title: str = "", rationale: str = "", status: str = "decided", approved_by_human: bool = False, superseded_by: str | None = None
) -> dict[str, Any]:
    """Registra ou atualiza decisão arquitetural em decisions respeitando a trava Decided."""
    return _WRITER.record_decision(workspace, decision_id=decision_id, title=title, rationale=rationale, status=status, approved_by_human=approved_by_human, superseded_by=superseded_by)


def project_upsert_gap(
    workspace: str = ".", *, gap_id: str = "", title: str = "", detail: str = "", spec_id: str | None = None, criterion_id: str | None = None, vision_item_id: str | None = None, blocking: bool = True, target_milestone: str = "", status: str = "open"
) -> dict[str, Any]:
    """Cria ou atualiza uma lacuna de alcançabilidade/integração em reachability_gaps."""
    return _WRITER.upsert_gap(workspace, gap_id=gap_id, title=title, detail=detail, spec_id=spec_id, criterion_id=criterion_id, vision_item_id=vision_item_id, blocking=blocking, target_milestone=target_milestone, status=status)


def _parse_module_summaries(raw: Any) -> dict[str, str] | None:
    """Aceita dict ou JSON string de objeto para summaries em project_sync_modules."""
    if raw is None:
        return None
    if isinstance(raw, str):
        if not raw.strip():
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("Campo 'summaries' deve ser um objeto JSON {path: resumo}.") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Campo 'summaries' deve ser um objeto JSON {path: resumo}.")
        mapping = parsed
    elif isinstance(raw, dict):
        mapping = raw
    else:
        raise ValueError("Campo 'summaries' deve ser um objeto {path: resumo} ou JSON string de objeto.")
    result: dict[str, str] = {}
    for key, val in mapping.items():
        if val is None:
            continue
        if isinstance(val, (bool, dict, list, tuple, set)):
            raise ValueError(f"Resumo inválido para '{key}' em 'summaries': esperado texto escalar, recebido {type(val).__name__}.")
        result[str(key)] = str(val)
    return result


def _collect_worktree_changed_paths(workspace: str) -> set[str] | None:
    """Coleta caminhos relativos alterados/novos no worktree (merge-base..HEAD + working tree)."""
    ws_dir = os.path.realpath(os.path.abspath(os.path.expanduser(str(workspace or "."))))
    git_base = ["git", "-c", "core.quotepath=false", "-C", ws_dir]
    changed: set[str] = set()
    try:
        main_root = resolve_project_store_root(workspace, prefer_canonical=True)
        main_head = read_git_head_sha(main_root)
        if not main_head:
            append_diagnostic_log("project_sync_modules", f"HEAD principal indisponível para worktree {ws_dir}")
            return None
        mb_proc = run_silent([*git_base, "merge-base", main_head, "HEAD"], timeout=10.0)
        mb_sha = mb_proc.stdout.strip()
        if mb_proc.returncode != 0 or len(mb_sha) != 40 or any(c not in "0123456789abcdefABCDEF" for c in mb_sha):
            append_diagnostic_log("project_sync_modules", f"Falha git merge-base ({mb_proc.returncode}) em {ws_dir}: {mb_proc.stderr.strip() or mb_sha}")
            return None
        for cmd in (
            [*git_base, "diff", "--name-only", f"{mb_sha}..HEAD"],
            [*git_base, "diff", "--name-only", "HEAD"],
            [*git_base, "diff", "--name-only", "--cached"],
            [*git_base, "ls-files", "--others", "--exclude-standard"],
        ):
            proc = run_silent(cmd, timeout=10.0)
            if proc.returncode != 0:
                append_diagnostic_log("project_sync_modules", f"Falha git ({proc.returncode}) em {ws_dir}: {proc.stderr.strip()}")
                return None
            changed.update(n for ln in proc.stdout.splitlines() if (n := ln.replace("\\", "/").strip()))
    except OSError as exc:
        append_diagnostic_log("project_sync_modules", f"Erro OSError ao coletar diff do worktree {ws_dir}: {exc}")
        return None
    return changed


def project_sync_modules(workspace: str = ".", *, summaries: dict[str, str] | str | None = None) -> dict[str, Any]:
    """Sincroniza módulos reais encontrados no disco com a tabela modules (incremental em worktree secundário)."""
    parsed_summaries = _parse_module_summaries(summaries)
    is_sec = is_secondary_git_worktree(workspace)
    scoped_paths = _collect_worktree_changed_paths(workspace) if is_sec else None
    return _WRITER.sync_modules(
        workspace,
        scan_disk_modules(workspace),
        summaries=parsed_summaries,
        prune_missing=not is_sec,
        scoped_paths=scoped_paths,
    )


def project_upsert_note(
    workspace: str = ".", *, note_id: str = "", kind: str = "", topic: str = "", body: str = "", priority: str = "medium", path_globs: list[str] | tuple[str, ...] | str | None = None
) -> dict[str, Any]:
    """Cria ou atualiza uma nota de conhecimento estruturado em knowledge_notes."""
    return _WRITER.upsert_note(workspace, note_id=note_id, kind=kind, topic=topic, body=body, priority=priority, path_globs=path_globs)


def project_migrate_legacy(workspace: str = ".", *, retire_legacy_files: bool = False) -> dict[str, Any]:
    """Migra artefatos legados (visão, specs, arquitetura, contexto e tarefas) para .agents/project.db e project.sql."""
    artifacts = collect_legacy_project_artifacts(workspace)
    disk_modules = scan_disk_modules(workspace)
    _CORE.ensure_db(workspace)
    ws_name = str(artifacts.get("workspace_name") or "project")
    wrote = False
    exported = False
    migrated_tasks = 0
    try:
        _WRITER.upsert_meta(workspace, "name", ws_name, export=False)
        wrote = True
        _WRITER.upsert_meta(workspace, "migrated_from_legacy", "true", export=False)
        for item in artifacts["vision_items"]:
            _WRITER.upsert_vision(workspace, item_id=item["id"], milestone=item["milestone"], domain=item["domain"], title=item["title"], description=item.get("description", ""), status=item.get("status", "planned"), export=False)
        for spec in artifacts["specs"]:
            _WRITER.upsert_spec(workspace, spec_id=spec["id"], title=spec["title"], proposal=spec.get("proposal", ""), tech_notes=spec.get("tech_notes", ""), status=spec.get("status", "draft"), export=False)
        for crit in artifacts["acceptance_criteria"]:
            _WRITER.upsert_criterion(workspace, criterion_id=crit["id"], spec_id=crit["spec_id"], given_when_then=crit["given_when_then"], status=crit.get("status", "pending"), export=False)
        for dec in artifacts["decisions"]:
            _WRITER.record_decision(workspace, decision_id=dec["id"], title=dec["title"], rationale=dec["rationale"], status=dec.get("status", "decided"), approved_by_human=bool(dec.get("approved_by_human", True)), export=False)
        mod_result = _WRITER.sync_modules(workspace, disk_modules, summaries=artifacts["module_summaries"], export=False)
        for note in artifacts["knowledge_notes"]:
            _WRITER.upsert_note(workspace, note_id=note["id"], kind=note["kind"], topic=note["topic"], body=note["body"], priority=note.get("priority", "medium"), export=False)
        for feature_slug, subtasks in sorted(artifacts.get("legacy_tasks", {}).items()):
            saved = save_feature_tasks(workspace, feature_slug, subtasks)
            if saved.get("ok"):
                migrated_tasks += int(saved.get("upserted_count", 0))
        sql_path = _CORE.export_deterministic_sql(workspace)
        exported = True
    finally:
        if wrote and not exported:
            _CORE.export_deterministic_sql(workspace)
    retired = retire_legacy_paths(workspace, artifacts["legacy_paths"]) if retire_legacy_files else []
    deferred = _CORE.is_sql_export_deferred(workspace)
    result: dict[str, Any] = {
        "ok": True,
        "sql_path": "" if deferred else str(sql_path),
        "migrated": {
            "meta": 2,
            "vision_items": len(artifacts["vision_items"]),
            "specs": len(artifacts["specs"]),
            "acceptance_criteria": len(artifacts["acceptance_criteria"]),
            "decisions": len(artifacts["decisions"]),
            "modules": mod_result["synced"],
            "knowledge_notes": len(artifacts["knowledge_notes"]),
            "tasks": migrated_tasks,
        },
        "legacy_paths_found": artifacts["legacy_paths"],
        "retired_paths": retired,
    }
    if deferred:
        result["sql_deferred"] = True
    return result


def dispatch_project_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Despacha chamadas MCP das 10 ferramentas project_* para a função de serviço correspondente."""
    ws = str(args.get("workspace") or ".")
    if name == "project_init":
        return project_init(ws, name=args.get("name", ""), stack=args.get("stack", ""), verify_cmd=args.get("verify_cmd", ""), summary=args.get("summary", ""), source_roots=args.get("source_roots"), test_roots=args.get("test_roots"), sensitive_paths=args.get("sensitive_paths"), rebuild_from_sql=bool(args.get("rebuild_from_sql", False)))
    if name == "project_query":
        return project_query(ws, sql=args.get("sql", ""), params=args.get("params"), limit=args.get("limit", 200))
    if name == "project_upsert_vision":
        return project_upsert_vision(ws, item_id=args.get("id") or args.get("item_id", ""), milestone=args.get("milestone", ""), domain=args.get("domain", ""), title=args.get("title", ""), description=args.get("description", ""), status=args.get("status", "planned"))
    if name == "project_upsert_spec":
        return project_upsert_spec(ws, spec_id=args.get("id") or args.get("spec_id", ""), title=args.get("title", ""), milestone=args.get("milestone", ""), scope_kind=args.get("scope_kind", "user_facing"), domain_scope=args.get("domain_scope", ""), vision_item_ids=args.get("vision_item_ids"), depends_on_specs=args.get("depends_on_specs"), proposal=args.get("proposal", ""), tech_notes=args.get("tech_notes", ""), rejected_alternatives=args.get("rejected_alternatives", "[]"), status=args.get("status", "draft"))
    if name == "project_upsert_criterion":
        return project_upsert_criterion(ws, criterion_id=args.get("id") or args.get("criterion_id", ""), spec_id=args.get("spec_id", ""), given_when_then=args.get("given_when_then", ""), status=args.get("status", "pending"), entry_point=args.get("entry_point", ""), e2e_evidence=args.get("e2e_evidence", ""), vision_item_id=args.get("vision_item_id"), allow_oversized_decision_id=args.get("allow_oversized_decision_id", ""))
    if name == "project_record_decision":
        return project_record_decision(ws, decision_id=args.get("id") or args.get("decision_id", ""), title=args.get("title", ""), rationale=args.get("rationale", ""), status=args.get("status", "decided"), approved_by_human=bool(args.get("approved_by_human", False)), superseded_by=args.get("superseded_by"))
    if name == "project_upsert_gap":
        return project_upsert_gap(ws, gap_id=args.get("id") or args.get("gap_id", ""), title=args.get("title", ""), detail=args.get("detail", ""), spec_id=args.get("spec_id"), criterion_id=args.get("criterion_id"), vision_item_id=args.get("vision_item_id"), blocking=bool(args.get("blocking", True)), target_milestone=args.get("target_milestone", ""), status=args.get("status", "open"))
    if name == "project_sync_modules":
        return project_sync_modules(ws, summaries=args.get("summaries"))
    if name == "project_upsert_note":
        return project_upsert_note(ws, note_id=args.get("id") or args.get("note_id", ""), kind=args.get("kind", ""), topic=args.get("topic", ""), body=args.get("body", ""), priority=args.get("priority", "medium"), path_globs=args.get("path_globs"))
    if name == "project_migrate_legacy":
        return project_migrate_legacy(ws, retire_legacy_files=bool(args.get("retire_legacy_files", False)))
    raise ValueError(f"Ferramenta de projeto desconhecida: '{name}'.")

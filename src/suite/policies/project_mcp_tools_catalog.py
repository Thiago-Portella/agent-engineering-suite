# Role: value
"""Catálogo declarativo imutável dos esquemas JSON das 10 ferramentas MCP de estado de projeto."""

from typing import Any

PROJECT_TOOLS_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "name": "project_init",
        "description": "Inicializa ou reconstrói o banco estruturado de estado do projeto (.agents/project.sql e cache SQLite) (params: workspace, name, stack, verify_cmd, source_roots, test_roots).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "name": {"type": "string", "default": ""},
                "stack": {"type": "string", "default": ""},
                "verify_cmd": {"type": "string", "default": ""},
                "summary": {"type": "string", "default": ""},
                "source_roots": {"type": "array", "items": {"type": "string"}},
                "test_roots": {"type": "array", "items": {"type": "string"}},
                "sensitive_paths": {"type": "array", "items": {"type": "string"}},
                "rebuild_from_sql": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "project_query",
        "description": (
            "Executa consulta SQL estritamente somente-leitura no banco estruturado "
            "(params: workspace, sql, params, limit). Tabelas: project_meta, vision_items, "
            "specs(id,title,milestone,scope_kind,domain_scope,status,updated_at), spec_vision_links, "
            "spec_dependencies(spec_id,depends_on_spec_id), "
            "acceptance_criteria(id,spec_id,given_when_then,status,entry_point,e2e_evidence), "
            "decisions(id,title,rationale,status,approved_by_human,updated_at), "
            "modules(path,role,summary,line_count), "
            "tasks(feature,subtask_id,title,role,target_files,context_files,reference_files,status,summary,updated_at), "
            "task_dependencies, knowledge_notes(id,kind,priority,topic,body,path_globs), "
            "reachability_gaps(id,spec_id,criterion_id,title,blocking,status), "
            "review_audits(id,spec_id,reviewer_role,verdict,created_at), review_verifications, "
            "gate_telemetry(gate_stage,rule_code,outcome,hit_count)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "sql": {"type": "string"},
                "params": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "default": 200},
            },
            "required": ["sql"],
        },
    },
    {
        "name": "project_upsert_vision",
        "description": "Cria ou atualiza um item de visão/roadmap do projeto por milestone e domínio (params: workspace, id, milestone, domain, title, description, status).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "id": {"type": "string"},
                "milestone": {"type": "string"},
                "domain": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string", "default": ""},
                "status": {"type": "string", "enum": ["planned", "partial", "live", "deferred"], "default": "planned"},
            },
            "required": ["id", "milestone", "domain", "title"],
        },
    },
    {
        "name": "project_upsert_spec",
        "description": "Cria ou atualiza uma especificação formal (Proposal/Behaviour/Tech) com escopo e alternativas rejeitadas (params: workspace, id, title, milestone, scope_kind, domain_scope, vision_item_ids, depends_on_specs, proposal, tech_notes, rejected_alternatives, status).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "id": {"type": "string"},
                "title": {"type": "string"},
                "milestone": {"type": "string", "default": ""},
                "scope_kind": {"type": "string", "enum": ["user_facing", "foundation_scope"], "default": "user_facing"},
                "domain_scope": {"type": "string", "default": ""},
                "vision_item_ids": {"type": "array", "items": {"type": "string"}},
                "depends_on_specs": {"type": "array", "items": {"type": "string"}},
                "proposal": {"type": "string", "default": ""},
                "tech_notes": {"type": "string", "default": ""},
                "rejected_alternatives": {"type": "array", "items": {"type": "string"}},
                "status": {"type": "string", "enum": ["draft", "active", "completed", "archived"], "default": "draft"},
            },
            "required": ["id", "title"],
        },
    },
    {
        "name": "project_upsert_criterion",
        "description": "Cria ou atualiza um critério de aceitação Given/When/Then vinculado a uma spec e evidência E2E (params: workspace, id, spec_id, given_when_then [opcional em update], status, entry_point, e2e_evidence, vision_item_id).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "id": {"type": "string"},
                "spec_id": {"type": "string"},
                "given_when_then": {
                    "type": "string",
                    "description": "Obrigatória ao criar critério novo; opcional ao atualizar critério existente (preserva valor atual quando omitida/vazia).",
                },
                "status": {
                    "type": "string",
                    "enum": ["pending", "unit_only", "verified_e2e", "foundation_deferred"],
                    "default": "pending",
                },
                "entry_point": {"type": "string", "default": ""},
                "e2e_evidence": {"type": "string", "default": ""},
                "vision_item_id": {"type": "string"},
                "allow_oversized_decision_id": {"type": "string"},
            },
            "required": ["id", "spec_id"],
        },
    },
    {
        "name": "project_record_decision",
        "description": "Registra ou atualiza decisão arquitetural protegendo itens 'decided' contra alteração sem aprovação humana (params: workspace, id, title, rationale, status, approved_by_human, superseded_by).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "id": {"type": "string"},
                "title": {"type": "string"},
                "rationale": {"type": "string"},
                "status": {"type": "string", "enum": ["decided", "superseded"], "default": "decided"},
                "approved_by_human": {"type": "boolean", "default": False},
                "superseded_by": {"type": "string"},
            },
            "required": ["id", "title", "rationale"],
        },
    },
    {
        "name": "project_upsert_gap",
        "description": "Registra ou atualiza uma lacuna de alcançabilidade/integração vinculada a spec, critério ou visão (params: workspace, id, title, detail, spec_id, criterion_id, vision_item_id, blocking, status).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "id": {"type": "string"},
                "title": {"type": "string"},
                "detail": {"type": "string", "default": ""},
                "spec_id": {"type": "string"},
                "criterion_id": {"type": "string"},
                "vision_item_id": {"type": "string"},
                "blocking": {"type": "boolean", "default": True},
                "target_milestone": {"type": "string", "default": ""},
                "status": {"type": "string", "enum": ["open", "resolved"], "default": "open"},
            },
            "required": ["id", "title"],
        },
    },
    {
        "name": "project_sync_modules",
        "description": "Sincroniza o catálogo de módulos de produção em disco com a tabela modules e regenera visões derivadas (params: workspace, summaries).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "summaries": {"type": "object", "additionalProperties": {"type": "string"}},
            },
        },
    },
    {
        "name": "project_upsert_note",
        "description": "Cria ou atualiza uma nota estruturada de inteligência, padrão, armadilha ou convenção do projeto (params: workspace, id, kind, priority, topic, body, path_globs).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["intelligence", "pattern", "pitfall", "convention"]},
                "priority": {"type": "string", "enum": ["critical", "high", "medium", "low"], "default": "medium"},
                "topic": {"type": "string"},
                "body": {"type": "string"},
                "path_globs": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["id", "kind", "topic", "body"],
        },
    },
    {
        "name": "project_migrate_legacy",
        "description": "Migra arquivos legados (.agents/context, specs/, .tmp/tasks) para o banco estruturado do projeto (params: workspace, retire_legacy_files).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "retire_legacy_files": {"type": "boolean", "default": False},
            },
        },
    },
)

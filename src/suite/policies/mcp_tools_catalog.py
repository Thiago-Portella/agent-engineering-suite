# Role: value
"""Catálogo declarativo imutável dos esquemas JSON das ferramentas expostas pelo servidor MCP."""

from typing import Any

from suite.policies.project_mcp_tools_catalog import PROJECT_TOOLS_CATALOG
from suite.policies.workspace_mcp_tools_catalog import WORKSPACE_TOOLS_CATALOG

CORE_TOOLS_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "name": "suite_status",
        "description": "Retorna versão, estado de $PLUGIN_DATA/.venv, pacotes ativos e status do auto-updater Git.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "suite_update",
        "description": "Executa verificação de atualização via Git e sincroniza/repara $PLUGIN_DATA/.venv.",
        "inputSchema": {"type": "object", "properties": {"force": {"type": "boolean"}}},
    },
    {
        "name": "presence_status",
        "description": "Lista sessões de agentes ativas/recentes e arquivos tocados no repositório (params: workspace, conv_id).",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string", "default": "."}, "conv_id": {"type": "string", "default": ""}},
        },
    },
    {
        "name": "check_code_gates",
        "description": "Valida Gate U7 (Role:, <= 350 linhas prod / <= 500 testes, nomes) e AST multi-linguagem em um arquivo (params: file_path, workspace, content, is_new_file).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "workspace": {"type": "string", "default": ""},
                "content": {"type": "string"},
                "is_new_file": {"type": "boolean"},
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "verify_full_suite",
        "description": "Executa suíte completa na raiz, checa cobertura AST de novos módulos, mutação AST diff-scoped e diff-coverage, gravando recibo exit 0 (params: workspace, conv_id).",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string", "default": "."}, "conv_id": {"type": "string", "default": "default"}},
        },
    },
    {
        "name": "record_review_verdict",
        "description": (
            "Registra veredito criptográfico assinado por subagente revisor (spec-reviewer ou security-reviewer) "
            "(params: reviewer_role, verdict, conv_id=<SEU_SUBAGENT_ID_NAO_RAIZ>, workspace, spec_id, summary, "
            "evidence=objeto JSON dict (não string) {reachability: list[str], orphans_checked: bool, "
            "vision_alignment: str, e2e_evidence: str}, verifications: list[dict] (cada item requer target_id >= 2 chars), "
            "gaps: list[dict])."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "conv_id": {"type": "string"},
                "reviewer_role": {"type": "string", "enum": ["spec-reviewer", "security-reviewer"]},
                "verdict": {"type": "string", "enum": ["APPROVED", "REJECTED"]},
                "summary": {"type": "string", "default": ""},
                "spec_id": {"type": "string"},
                "evidence": {
                    "type": "object",
                    "description": "Objeto JSON dict (não string).",
                    "properties": {
                        "reachability": {"type": "array", "items": {"type": "string"}},
                        "orphans_checked": {"type": "boolean"},
                        "vision_alignment": {"type": "string"},
                        "e2e_evidence": {"type": "string"},
                    },
                },
                "gaps": {"type": "array", "items": {"type": "object"}},
                "verifications": {
                    "type": "array",
                    "description": "Obrigatorio para spec-reviewer emitir APPROVED quando o workspace possui .agents/project.db.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string", "enum": ["criterion", "vision", "promise"]},
                            "target_id": {"type": "string", "minLength": 2},
                            "writer_ref": {"type": "string"},
                            "consumer_ref": {"type": "string"},
                            "test_ref": {"type": "string"},
                            "outcome": {"type": "string", "enum": ["fulfilled_full", "simplified_with_cut", "not_met"]},
                            "notes": {"type": "string", "default": ""},
                        },
                        "required": ["kind", "target_id", "writer_ref", "consumer_ref", "test_ref", "outcome"],
                    },
                },
            },
            "required": ["conv_id", "reviewer_role", "verdict"],
        },
    },
    {
        "name": "gate_status",
        "description": "Inspeciona prontidão da árvore da sessão (dirty_code, digest SHA-256 e revisões pendentes) (params: workspace, conv_id).",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string", "default": "."}, "conv_id": {"type": "string", "default": "default"}},
        },
    },
    {
        "name": "run_mutation_check",
        "description": "Executa mutação AST incremental segura em um módulo Python contra um comando de teste (params: target_file, test_command, workspace, max_mutants, fast).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_file": {"type": "string"},
                "test_command": {"type": "string"},
                "workspace": {"type": "string", "default": "", "description": "Raiz do projeto alvo para resolver target_file relativo e .venv."},
                "max_mutants": {"type": "integer", "default": 12},
                "fast": {"type": "boolean", "default": False},
            },
            "required": ["target_file", "test_command"],
        },
    },
    {
        "name": "telemetry_scan",
        "description": "Inspeciona perfil de software, módulos candidatos e logs .jsonl para telemetria MCP (params: project_dir).",
        "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string", "default": "."}}},
    },
    {
        "name": "telemetry_migrate_jsonl",
        "description": "Importa arquivos .jsonl legados para logs/telemetry.db (5 tabelas SQLite WAL) (params: project_dir, purge_legacy).",
        "inputSchema": {
            "type": "object",
            "properties": {"project_dir": {"type": "string", "default": "."}, "purge_legacy": {"type": "boolean", "default": False}},
        },
    },
    {
        "name": "telemetry_verify",
        "description": "Valida inicialização fora da raiz e integridade SQLite de um servidor MCP de telemetria (params: project_dir, server_rel).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string", "default": "."},
                "server_rel": {"type": "string", "default": "mcp/telemetry_server/server.py"},
            },
        },
    },
    {
        "name": "telemetry_register_plugin",
        "description": "Registra com proteção anti-traversal um servidor MCP de telemetria local como plugin (params: name, display_name, server_path, description).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "display_name": {"type": "string"},
                "server_path": {"type": "string"},
                "description": {"type": "string", "default": ""},
            },
            "required": ["name", "display_name", "server_path"],
        },
    },
    {
        "name": "tasks_status",
        "description": "Retorna progresso agregado e integridade do DAG de subtarefas (.agents/project.db ou .tmp/tasks/<feature>). Se save_tasks for informado, persiste as subtarefas em .agents/project.db antes de retornar o status atualizado (params: workspace, feature, save_tasks).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "feature": {"type": "string"},
                "save_tasks": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["feature"],
        },
    },
    {
        "name": "tasks_ready",
        "description": "Seleciona a próxima onda de subtarefas prontas com disjunção estrita de arquivos (params: workspace, feature, max_parallel).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "feature": {"type": "string"},
                "max_parallel": {"type": "integer", "default": 4},
            },
            "required": ["feature"],
        },
    },
    {
        "name": "tasks_complete",
        "description": "Marca uma subtarefa como concluída atomicamente e atualiza o resumo da feature (params: workspace, feature, subtask_id, summary).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "feature": {"type": "string"},
                "subtask_id": {"type": "string"},
                "summary": {"type": "string", "default": ""},
                "agent_id": {"type": "string"},
            },
            "required": ["feature", "subtask_id"],
        },
    },
    {
        "name": "tmp_clean",
        "description": "Avalia e remove artefatos expirados em .tmp/, protegendo tarefas e sessões ativas (params: workspace, dry_run).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "external_days": {"type": "integer", "default": 7},
                "task_days": {"type": "integer", "default": 30},
                "session_days": {"type": "integer", "default": 7},
                "dry_run": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "workspace_doctor",
        "description": "Executa diagnóstico completo do workspace: contexto MVI, runtime/.venv, SQLite e higiene de .tmp/ (params: workspace).",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string", "default": "."}},
        },
    },
    {
        "name": "session_bundle",
        "description": "Gerencia ciclo de vida (init, update, close) de session bundles em .tmp/sessions/<id>/ (params: workspace, action, session_id).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "action": {"type": "string", "enum": ["init", "update", "close"]},
                "session_id": {"type": "string"},
                "goal": {"type": "string", "default": ""},
                "mode": {"type": "string", "enum": ["light", "full"], "default": "light"},
                "phase": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "note": {"type": "string"},
                "status": {"type": "string", "enum": ["completed", "aborted"]},
                "summary": {"type": "string"},
            },
            "required": ["action", "session_id"],
        },
    },
    {
        "name": "code_intel",
        "description": "Gera repo_map multi-stack ou blast_radius (definidores, chamadores e refs em configs) somente-leitura com cache incremental (params: workspace, mode, symbol, file_path, focus_paths, max_lines, max_refs).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "mode": {"type": "string", "enum": ["repo_map", "blast_radius"], "default": "repo_map"},
                "symbol": {"type": "string", "default": ""},
                "file_path": {"type": "string", "default": ""},
                "focus_paths": {"type": "array", "items": {"type": "string"}},
                "max_lines": {"type": "integer", "default": 120},
                "max_refs": {"type": "integer", "default": 50},
            },
        },
    },
)

TOOLS_CATALOG: tuple[dict[str, Any], ...] = (*CORE_TOOLS_CATALOG, *WORKSPACE_TOOLS_CATALOG, *PROJECT_TOOLS_CATALOG)

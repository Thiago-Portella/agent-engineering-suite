# Role: value
"""Catálogo declarativo imutável dos esquemas JSON das ferramentas expostas pelo servidor MCP."""

from typing import Any

TOOLS_CATALOG: tuple[dict[str, Any], ...] = (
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
        "description": "Lista sessões de agentes ativas/recentes e arquivos tocados no repositório.",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string", "default": "."}, "conv_id": {"type": "string", "default": ""}},
        },
    },
    {
        "name": "check_code_gates",
        "description": "Valida Gate U7 (Role:, <= 250 linhas, nomes) e AST multi-linguagem em um arquivo.",
        "inputSchema": {
            "type": "object",
            "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}, "is_new_file": {"type": "boolean"}},
            "required": ["file_path"],
        },
    },
    {
        "name": "verify_full_suite",
        "description": "Executa suíte completa na raiz, checa cobertura de novos módulos, mutação em policy/value e grava recibo exit 0.",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string", "default": "."}, "conv_id": {"type": "string", "default": "default"}},
        },
    },
    {
        "name": "record_review_verdict",
        "description": "Registra veredito criptográfico assinado por subagente revisor (spec-reviewer ou security-reviewer).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "default": "."},
                "conv_id": {"type": "string"},
                "reviewer_role": {"type": "string", "enum": ["spec-reviewer", "security-reviewer"]},
                "verdict": {"type": "string", "enum": ["APPROVED", "REJECTED"]},
                "summary": {"type": "string", "default": ""},
            },
            "required": ["conv_id", "reviewer_role", "verdict"],
        },
    },
    {
        "name": "gate_status",
        "description": "Inspeciona prontidão da árvore da sessão (dirty_code, digest SHA-256 e revisões pendentes).",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string", "default": "."}, "conv_id": {"type": "string", "default": "default"}},
        },
    },
    {
        "name": "run_mutation_check",
        "description": "Executa mutação AST incremental segura em um módulo Python contra um comando de teste.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_file": {"type": "string"},
                "test_command": {"type": "string"},
                "max_mutants": {"type": "integer", "default": 12},
            },
            "required": ["target_file", "test_command"],
        },
    },
    {
        "name": "telemetry_scan",
        "description": "Inspeciona perfil de software, módulos candidatos e logs .jsonl para telemetria MCP.",
        "inputSchema": {"type": "object", "properties": {"project_dir": {"type": "string", "default": "."}}},
    },
    {
        "name": "telemetry_migrate_jsonl",
        "description": "Importa arquivos .jsonl legados para logs/telemetry.db (5 tabelas SQLite WAL).",
        "inputSchema": {
            "type": "object",
            "properties": {"project_dir": {"type": "string", "default": "."}, "purge_legacy": {"type": "boolean", "default": False}},
        },
    },
    {
        "name": "telemetry_verify",
        "description": "Valida inicialização fora da raiz e integridade SQLite de um servidor MCP de telemetria.",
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
        "description": "Registra com proteção anti-traversal um servidor MCP de telemetria local como plugin.",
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
)

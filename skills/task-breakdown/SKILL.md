---
name: task-breakdown
description: Quebra funcionalidades complexas (>= 4 arquivos ou múltiplos componentes) em subtarefas atômicas no DAG SQLite-first (tasks/task_dependencies em .agents/project.db), com critérios binários e lotes prontos para tasks_ready.
---

# Task Breakdown (SQLite-First DAG)

Decompõe entregas complexas em subtarefas verificáveis no grafo DAG em `.agents/project.db` (`tasks` e `task_dependencies`, com dump determinístico em `.agents/project.sql`), ordenadas por dependência e compatíveis com os Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`) e com `parallel-execution`.

## Fluxo Operacional
1. **MCP-First em Projetos-Alvo:** `bin/suite-cli` vive apenas na pasta do plugin (não existe na raiz de projetos-alvo). Use diretamente as MCP tools `project_query`, `tasks_status`, `tasks_ready`, `tasks_complete`, `project_sync_modules` e `tmp_clean`; recorra ao CLI pelo caminho absoluto do plugin (`<plugin>/bin/suite-cli`) somente se CLI for necessário.
2. **Delegar ao `task-manager`:** Chame `invoke_subagent(TypeName="task-manager", Role="Task Manager", Prompt=...)` passando objetivo, `spec_id`, critérios em `acceptance_criteria`, decisões `**Decided**`, `context_files` e `reference_files`. Se faltar requisito ou contexto crítico, o `task-manager` deve parar cedo e devolver `## Missing Information` + `## Suggested Prompt` em vez de chutar escopo.
3. **Validar Grafo DAG em `.agents/project.db`:** Exija em cada subtarefa `suggested_agent` obrigatório, `agent_id` (preenchido na conclusão via `tasks_complete`), `context_files`/`reference_files` como objetos `{"path", "lines", "reason"}`, `depends_on` (`task_dependencies`) acíclico, arquivos-alvo 100% disjuntos para paralelismo e critérios binários vinculados à spec. Valide diretamente via MCP `project_query`, `tasks_status` e `tasks_ready` (com `max_parallel=4`).
4. **Apresentar Ondas e Encadear Execução:** Mostre a sequência de ondas ao usuário antes de codar; para ondas paralelas, siga a skill `parallel-execution`, marcando entregas com MCP `tasks_complete` (informando `agent_id`), sincronizando módulos (`project_sync_modules`) e limpando artefatos temporários vencidos com `tmp_clean`.

## Regra Anti-Funil & Planejamento Multi-Spec
- **Anti-Funil (Onda 1 → Onda 2):** Fatie micro-contratos (`value`/`port`, DTOs e interfaces) na Onda 1 antes dos adaptadores e serviços para liberar máxima largura paralela na Onda 2, evitando ondas sequenciais largas com 1 único `coder`.
- **Dependências Multi-Spec (`depends_on_specs` / `spec_dependencies`):** Ao planejar múltiplas specs de um marco, registre dependências acíclicas via MCP `project_upsert_spec(..., depends_on_specs=[...])` (persistidas na tabela `spec_dependencies`) para que `spec_wave.py` libere em paralelo apenas specs disjuntas cujas dependências já estejam `completed`.

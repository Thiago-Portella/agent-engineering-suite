---
name: task-breakdown
description: Quebra funcionalidades complexas (>= 4 arquivos ou múltiplos componentes) em subtarefas atômicas no DAG SQLite-first (tasks/task_dependencies em .agents/project.db), com critérios binários e lotes prontos para tasks_ready.
---

# Task Breakdown (SQLite-First DAG)

Decompõe entregas complexas em subtarefas verificáveis no grafo DAG em `.agents/project.db` (`tasks` e `task_dependencies`, com dump determinístico em `.agents/project.sql`), ordenadas por dependência e compatíveis com os Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`) e com `parallel-execution`.

## Fluxo Operacional
1. **Delegar ao `task-manager`:** Chame `invoke_subagent(TypeName="task-manager", Role="Task Manager", Prompt=...)` passando objetivo, `spec_id`, critérios em `acceptance_criteria`, decisões `**Decided**`, `context_files` e `reference_files`. Se faltar requisito ou contexto crítico, o `task-manager` deve parar cedo e devolver `## Missing Information` + `## Suggested Prompt` em vez de chutar escopo.
2. **Validar Grafo DAG em `.agents/project.db`:** Exija em cada subtarefa `suggested_agent` obrigatório, `agent_id` (preenchido via `--agent-id` na conclusão), `context_files`/`reference_files` como objetos `{"path", "lines", "reason"}`, `depends_on` (`task_dependencies`) acíclico, arquivos-alvo 100% disjuntos para paralelismo e critérios binários vinculados à spec. Valide com `bin/suite-cli tasks status --workspace . --feature <feat>` e `bin/suite-cli tasks ready --workspace . --feature <feat> --max-parallel 4` (ou MCP `tasks_status`/`tasks_ready`).
3. **Apresentar Ondas e Encadear Execução:** Mostre a sequência de ondas ao usuário antes de codar; para ondas paralelas, siga a skill `parallel-execution`, marcando entregas com `tasks_complete` (`suite-cli tasks complete` com `--agent-id`), sincronizando módulos (`project_sync_modules`) e limpando artefatos temporários vencidos com `tmp_clean` (`suite-cli tmp clean`).

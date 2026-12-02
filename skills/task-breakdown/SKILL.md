---
name: task-breakdown
description: Quebra funcionalidades complexas (>= 4 arquivos ou múltiplos componentes) em subtarefas atômicas com grafo DAG (.tmp/tasks/), critérios binários de aceitação e lotes paralelos prontos para suite-cli tasks ready.
---

# Task Breakdown

Decompõe entregas complexas em subtarefas verificáveis ordenadas por dependência e compatíveis com os Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`) e com `parallel-execution`.

## Fluxo Operacional
1. **Delegar ao `task-manager`:** Chame `invoke_subagent(TypeName="task-manager", Role="Task Manager", Prompt=...)` passando objetivo, Spec/`**Decided**`, `context_files` e `reference_files`. Se faltar requisito ou contexto crítico, o `task-manager` deve parar cedo e devolver `## Missing Information` + `## Suggested Prompt` em vez de chutar escopo.
2. **Validar Grafo Schema v2 em `.tmp/tasks/<feature>/`:** Exija em cada `subtask_NN.json` `suggested_agent` obrigatório, `agent_id` (preenchido via `--agent-id` na conclusão), `context_files`/`reference_files` como objetos `{"path", "lines", "reason"}` (proibidas strings simples), DAG acíclico, arquivos 100% disjuntos para paralelismo e critérios binários. Valide com `bin/suite-cli tasks status --workspace . --feature <feat>` e `bin/suite-cli tasks ready --workspace . --feature <feat> --max-parallel 4` (ou MCP `tasks_status`/`tasks_ready`).
3. **Apresentar Ondas e Encadear Execução:** Mostre a sequência de ondas ao usuário antes de codar; para ondas paralelas, siga a skill `parallel-execution`, marcando entregas com `suite-cli tasks complete` (informando `--agent-id` quando disponível) e limpando vencidos com `suite-cli tmp clean`.

---
name: task-breakdown
description: Quebra funcionalidades complexas (>= 4 arquivos ou múltiplos componentes) em subtarefas atômicas com grafo de dependências, critérios binários de aceitação e marcação de paralelismo.
---

# Task Breakdown

Decompõe entregas complexas em subtarefas verificáveis ordenadas por dependência e compatíveis com os Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`).

## Fluxo Operacional
1. **Delegar ao `task-manager`:** Chame `invoke_subagent(TypeName="task-manager", Role="Task Manager", Prompt=...)` passando objetivo, Spec/`**Decided**`, `context_files` e `reference_files`.
2. **Validar Grafo em `.tmp/tasks/<feature>/`:** Confirme ausência de ciclos em `depends_on`, ausência de colisão de arquivos em tarefas `parallel: true` e critérios estritamente binários em cada `subtask_NN.json`.
3. **Apresentar Ondas:** Mostre a sequência de ondas ao usuário antes de iniciar a codificação em lote.

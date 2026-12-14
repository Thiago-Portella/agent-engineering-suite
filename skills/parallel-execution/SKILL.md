---
name: parallel-execution
description: Protocolo determinístico de ondas paralelas sobre o grafo DAG SQLite-first (.agents/project.db), lote tasks ready com arquivos 100% disjuntos, disparo simultâneo de múltiplos coders, barreira de sincronização e certificação unificada final.
---

# Parallel Execution (SQLite-First DAG)

Executa ondas paralelas seguras sobre subtarefas decompostas no grafo DAG (`tasks` / `task_dependencies` em `.agents/project.db` + `.agents/project.sql`) impedindo colisões de escrita e garantindo certificação completa e Rigor Crítico Matemático ao final.

> **Governança sob o `orchestrator`:** O `orchestrator` chama `tasks_ready`, `tasks_complete`, `project_sync_modules` e `tmp_clean` diretamente via MCP da suíte (ou delega `tasks ready` / `tasks complete` ao `task-manager`, e comandos CLI espelho como `tmp clean` ao `coder` ou `test-engineer`).

## Protocolo em 5 Passos

1. **Obter Lote Determinístico (`tasks ready`):**
   - Chame MCP `tasks_ready` (`workspace`, `feature`, `max_parallel: 4`) ou execute `bin/suite-cli tasks ready --workspace . --feature <feat> --max-parallel 4` (delegado ao `task-manager` quando via CLI).
   - Prossiga apenas se o DAG estiver livre de ciclos e o lote retornado tiver arquivos-alvo 100% disjuntos entre subtarefas.

2. **Disparar Múltiplos `coder` no Mesmo Turno (Manual ou `run_workflow`):**
   - **Via `run_workflow` (`ScriptPath` — recomendado para ondas `N >= 3`):** execute `skills/parallel-execution/scripts/dag_wave.py` passando `{workspace, feature, tasks}` do lote disjunto de `tasks_ready`; o script dispara cada `coder` em `parallel()` com `workspace="inherit"`, `model="inherit"`, `schema` tipado e `try/except` por item.
   - **Via `invoke_subagent` direto:** invoque os `coder` da onda em paralelo no mesmo turno (preferencialmente com `Workspace="share"` ou fronteira de arquivos disjuntos comprovada).
   - Em ambos os modos, passe explicitamente a cada `coder` apenas seu escopo de arquivos, `context_files`, `reference_files`, decisões `**Decided**` e critérios binários da spec em `.agents/project.db`.

3. **Barreira de Sincronização por Onda:**
   - Aguarde todos os subagentes da onda concluírem antes de iniciar a onda seguinte.
   - Reconcilie interfaces compartilhadas, verifique `git status`/`git diff` e registre cada subtarefa concluída com MCP `tasks_complete` ou `bin/suite-cli tasks complete --workspace . --feature <feat> --subtask <NN> --summary "<resumo>" [--agent-id <id>]` (delegado ao `task-manager` quando via CLI).

4. **Isolamento de Falha Parcial:**
   - Se uma subtarefa da onda falhar, isole-a sem marcar conclusão e **não** avance subtarefas dependentes no DAG (`depends_on`).
   - Acione a skill `debugger` para corrigir a causa raiz da subtarefa falhada ou replaneje com `task-manager` antes da próxima onda.

5. **Certificação Unificada Final e Higiene `.tmp/`:**
   - Encerradas todas as ondas, sincronize módulos alterados via `project_sync_modules` (regenerando `.agents/project.sql`) e, se a superfície pública mudou, delegue ao `doc-writer` a atualização do `README.md`.
   - Acione `test-engineer` para rodar a suíte completa sem filtros (`bin/suite-cli verify --workspace . --conv-id <sub_id>` ou `python tools/dev.py check`, garantindo `exit 0` e mutantes mortos).
   - Em alterações não-triviais (`>= 2` módulos de produção ou novo módulo), invoque `spec-reviewer` e `security-reviewer` em paralelo — preferencialmente via `run_workflow` com `ScriptPath: skills/closed-loop-engineering/scripts/blind_review_gate.py` — exigindo `record_review_verdict` (`APPROVED` + `evidence` estruturado completo sobre o SHA-256 final).
   - Quando a feature encerrar, limpe artefatos vencidos de `.tmp/` com MCP `tmp_clean` ou `bin/suite-cli tmp clean --workspace . --external-days 7 --task-days 30 --dry-run` seguido da execução real (sob o `orchestrator`, via MCP ou delegado ao `coder`/`test-engineer`).

## Workflows Nativos (`run_workflow` com `ScriptPath`)

| Workflow (`ScriptPath`) | Uso Canônico | Contrato de Execução |
| :--- | :--- | :--- |
| `skills/parallel-execution/scripts/dag_wave.py` | Ondas disjuntas vindas de `tasks_ready` | Dispara `coder` em `parallel()` com `workspace="inherit"`, `model="inherit"` e `schema` tipado; retorna `{completed, failed}`. |
| `skills/closed-loop-engineering/scripts/blind_review_gate.py` | Fechamento de entrega macro (Invocação Cega mecânica) | Constrói prompts mínimos apenas com `workspace` e `spec_id` (ignorando campos extras), roda `spec-reviewer` + `security-reviewer` em `parallel()` e retorna vereditos tipados. |
| `skills/context-discovery/scripts/audit_fanout.py` | Leitura/auditoria em leque sobre `N` partições | Roda partições em `parallel()` com `model="flash"` default (sobrescrevível via `Args.model`), filtra itens limpos e retorna `{findings, errors}`. |

### Isolamento `try/except` em `parallel()` e Fan-Out de Tarefas de Usuário
- **Contra *fail-fast* em `parallel()`:** por padrão, uma exceção em um ramo cancela irmãos em andamento. Envolva cada chamada `await agent(...)` em `try/except` dentro da corrotina do item para capturar falhas parciais sem descartar os resultados válidos dos demais ramos.
- **Quando criar fan-out para tarefas de usuário:** prefira `run_workflow` (inline ou via `ScriptPath`) sempre que houver **`N >= 3` itens independentes** (arquivos, módulos, documentos, verificações) ou **pipelines de 2+ fases** (coleta → análise → síntese).
- **Custos, isolamento e saída:** use `model="flash"` em fan-outs de leitura/triagem (mantendo `model="inherit"` em escrita/revisão crítica), defina `schema` (`JSON Schema`) para agregação determinística em Python e só use `workspace="inherit"` em escrita quando os arquivos-alvo forem comprovadamente disjuntos.

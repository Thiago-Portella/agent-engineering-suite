---
name: parallel-execution
description: Protocolo determinístico de ondas paralelas com grafo de subtarefas (.tmp/tasks/), lote tasks ready com arquivos 100% disjuntos, disparo simultâneo de múltiplos coders, barreira de sincronização e certificação unificada final.
---

# Parallel Execution

Executa ondas paralelas seguras sobre subtarefas decompostas em `.tmp/tasks/<feature>/` impedindo colisões de escrita e garantindo certificação completa ao final.

> **Delegação sob o `orchestrator`:** Como o `orchestrator` não possui `run_command` nem MCP direto, delegue `tasks ready` e `tasks complete` ao `task-manager`, e delegue `tmp clean` ao `coder` ou `test-engineer`.

## Protocolo em 5 Passos

1. **Obter Lote Determinístico (`tasks ready`):**
   - Execute `bin/suite-cli tasks ready --workspace . --feature <feat> --max-parallel 4` (ou ferramenta MCP `tasks_ready` com `workspace`, `feature` e `max_parallel: 4`). Sob o `orchestrator`, delegue este passo ao `task-manager`.
   - Prossiga apenas se o DAG estiver livre de ciclos e o lote retornado tiver arquivos-alvo 100% disjuntos entre subtarefas.

2. **Disparar Múltiplos `coder` no Mesmo Turno:**
   - Invoque os `coder` da onda em paralelo no mesmo turno via `invoke_subagent` (preferencialmente com `Workspace="share"` ou fronteira de arquivos disjuntos comprovada).
   - Passe explicitamente a cada `coder` apenas seu escopo de arquivos, `context_files`, `reference_files`, decisões `**Decided**` e critérios binários.

3. **Barreira de Sincronização por Onda:**
   - Aguarde todos os subagentes da onda concluírem antes de iniciar a onda seguinte.
   - Reconcilie interfaces compartilhadas, verifique `git status`/`git diff` e registre cada subtarefa concluída com `bin/suite-cli tasks complete --workspace . --feature <feat> --subtask <NN> --summary "<resumo>" [--agent-id <id>]` (ou MCP `tasks_complete`). Sob o `orchestrator`, delegue o `tasks complete` ao `task-manager`.

4. **Isolamento de Falha Parcial:**
   - Se uma subtarefa da onda falhar, isole-a sem marcar conclusão e **não** avance subtarefas dependentes no DAG (`depends_on`).
   - Acione a skill `debugger` para corrigir a causa raiz da subtarefa falhada ou replaneje com `task-manager` antes da próxima onda.

5. **Certificação Unificada Final e Higiene `.tmp/`:**
   - Encerradas todas as ondas, se algum `coder` sinalizou módulos criados/movidos/removidos, delegue ao `doc-writer` a atualização de `docs/ARCHITECTURE.md` e documentação viva.
   - Acione `test-engineer` para rodar a suíte completa sem filtros (`bin/suite-cli verify --workspace . --conv-id <sub_id>` ou `python tools/dev.py check`, garantindo `exit 0` e mutantes mortos).
   - Em alterações não-triviais (`>= 2` módulos de produção ou novo módulo), invoque `spec-reviewer` e `security-reviewer` em paralelo exigindo `record_review_verdict` (`APPROVED`) sobre o SHA-256 final.
   - Quando a feature encerrar, limpe artefatos vencidos de `.tmp/` com `bin/suite-cli tmp clean --workspace . --external-days 7 --task-days 30 --dry-run` seguido da execução real (sob o `orchestrator`, delegue `tmp clean` ao `coder` ou `test-engineer`).

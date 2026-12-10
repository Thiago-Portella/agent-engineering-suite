---
name: context-setup
description: Inicializa (init), colhe aprendizados silenciosamente (harvest), compacta (compress) e migra contexto legado para o banco SQLite-first (.agents/project.db + .agents/project.sql) via context-manager.
---

# Context Setup (`init` | `harvest` | `compress` | `migrate`)

Mantém a fonte única de verdade estruturada do projeto em `.agents/project.db` (SQLite WAL, no `.gitignore`) e seu dump determinístico `.agents/project.sql` (versionado no Git) delegando ao subagente `context-manager` (ou chamando as tools MCP `project_*` diretamente no `orchestrator`).

## Núcleo Estruturado SQLite-First & Compatibilidade de Migração
- **Ferramentas Canônicas (`project_*`):** `project_init` (`project_meta`), `project_record_decision` (`decisions` com trava `**Decided**`), `project_upsert_note` (`knowledge_notes` densas e objetivas), `project_sync_modules` (`modules` sincronizada com o disco) e `project_migrate_legacy` (importação única de artefatos legados `.agents/context/` — `decisions-log.md`, `living-notes.md`, `project-intelligence.md` —, `specs/` e `.tmp/tasks/`).
- **Corte Limpo:** Após inicialização ou migração (`--retire-legacy`), não recrie Markdowns internos aposentados; mantenha cada nota estruturada concisa (`< 200` linhas equivalentes por tópico).

## Os 3 Modos Operacionais
1. **`init` (Bootstrap Automático Silencioso ou Manual):** Em projeto sem `.agents/project.db`, extrai metadados reais do código e executa `project_init` + `project_sync_modules` silenciosamente (sem wizard). Se detectar artefatos legados, executa ou recomenda `project_migrate_legacy`.
2. **`harvest` (Colheita Contínua Silenciosa):** Ao encerrar entregas grandes, grava aprendizados, decisões e módulos atualizados via `project_upsert_note`, `project_record_decision` e `project_sync_modules`, regenerando `.agents/project.sql`.
3. **`compress` (Compactação & Higiene):** Consolida notas redundantes em `knowledge_notes` mantendo registros abaixo de `200` linhas equivalentes e preservando integralmente decisões `status='decided'` (`**Decided**`).

## Fluxo Operacional
1. **Escolher Modo:** Determine `init`, `harvest`, `compress` ou `project_migrate_legacy`.
2. **Delegar ao `context-manager` (ou usar MCP no `orchestrator`):** Invoque `invoke_subagent(TypeName="context-manager", Role="Context Manager", Prompt=...)` passando workspace, modo (`silent=true` quando automático) e resumo da entrega.
3. **Validar Integridade SQLite:** Confirme `.agents/project.db` saudável (`workspace_doctor`), `.agents/project.sql` determinístico atualizado e tabela `modules` 100% sincronizada com o disco.

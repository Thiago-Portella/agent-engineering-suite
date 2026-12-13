---
name: context-setup
description: Inicializa (init), colhe aprendizados silenciosamente (harvest), compacta (compress) e migra artefatos legados para o banco SQLite-first (.agents/project.db + .agents/project.sql) diretamente via orchestrator (MCP project_*) ou bin/suite-cli project.
---

# Context Setup (`init` | `harvest` | `compress` | `migrate`)

Mantém a fonte única de verdade estruturada do projeto em `.agents/project.db` (SQLite WAL, no `.gitignore`) e seu dump determinístico `.agents/project.sql` (versionado no Git), executada diretamente pelo `orchestrator` via ferramentas MCP `project_*` (ou via CLI espelho `bin/suite-cli project`).

## Núcleo Estruturado SQLite-First
- **Ferramentas Canônicas (`project_*`):** `project_init` (`project_meta`), `project_record_decision` (`decisions` com trava `**Decided**`), `project_upsert_note` (`knowledge_notes` com `path_globs` para injeção JIT no `PreToolUse`), `project_sync_modules` (`modules` sincronizada com o disco) e `project_migrate_legacy` (importação única de artefatos Markdown legados de histórico).
- **Corte Limpo:** Após inicialização ou migração (`--retire-legacy`), mantenha apenas `.agents/project.db` + `.agents/project.sql` e `README.md` público; jamais recrie arquivos Markdown internos aposentados e mantenha cada nota concisa (`< 200` linhas equivalentes por tópico).

## Os 3 Modos Operacionais
1. **`init` (Bootstrap Automático Silencioso ou Manual):** Em projeto sem `.agents/project.db`, extrai metadados reais do código e executa `project_init` + `project_sync_modules` silenciosamente (sem wizard). Se detectar artefatos legados, executa ou recomenda `project_migrate_legacy`.
2. **`harvest` (Colheita Contínua Silenciosa):** Ao encerrar entregas, grava aprendizados com `path_globs` específicos via `project_upsert_note`, decisões via `project_record_decision` e módulos via `project_sync_modules`, regenerando `.agents/project.sql`.
3. **`compress` (Compactação & Higiene):** Consolida notas redundantes em `knowledge_notes` mantendo registros abaixo de `200` linhas equivalentes, revisando `path_globs` e preservando integralmente decisões `status='decided'` (`**Decided**`).

## Fluxo Operacional
1. **Escolher Modo:** Determine `init`, `harvest`, `compress` ou `project_migrate_legacy`.
2. **Executar via MCP no `orchestrator` (ou CLI Espelho):** Chame diretamente as tools MCP `project_init`, `project_upsert_note`, `project_record_decision`, `project_sync_modules` ou `project_migrate_legacy` no `orchestrator` (ou `bin/suite-cli project <subcomando>` quando via terminal).
3. **Validar Integridade SQLite:** Confirme `.agents/project.db` saudável (`workspace_doctor`), `.agents/project.sql` determinístico atualizado e tabela `modules` 100% sincronizada com o disco.

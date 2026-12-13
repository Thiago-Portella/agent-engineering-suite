---
name: code-execution
description: Executa a implementação de uma subtarefa focada delegando ao subagente coder com contexto de .agents/project.db, engenharia defensiva, closed-loop-engineering e handoff com boundary_checks.
---

# Code Execution

Orquestra a implementação atômica de código delegando ao subagente `coder` sob o contrato SQLite-first (`.agents/project.db`) e Engenharia Defensiva.

## Fluxo Operacional
1. **Empacotar Entrada (`.agents/project.db`):** Reúna o contrato da subtarefa, `context_files` e `reference_files` já descobertos, decisões `**Decided**`, `knowledge_notes` relevantes e critérios binários de aceitação.
2. **Exigir Checklist Pré-Edição de Engenharia Defensiva no `coder`:**
   - **Ground Truth Fail-Closed:** Proibido chutar constantes, IDs, offsets ou limites externos sem fonte comprovada; sem prova, parar e sinalizar lacuna.
   - **Raio de Explosão & Fronteiras:** Mapear chamadores, threads, escopo de locks (sem bloquear UI/RX) e ambos os lados produtor↔consumidor (`cross-layer`).
   - **Escrita Cirúrgica & Zero Fallback Destrutivo:** Não sobrescrever campos irmãos (`non-clobber`); proibido `except` retornando valor mágico, `if raw:` mascarando falha com sucesso falso, `0 or default` engolindo `0`/`False` ou `catch {}` silencioso.
   - **Observabilidade em I/O Externo & Anti-Viés de Teste Verde:** Registrar diagnóstico/log estruturado em fronteiras de I/O externo (hardware, rede, mobile, IPC) e nunca preservar bug comprovado para não quebrar teste antigo.
3. **Invocar `coder` com Handoff `boundary_checks`:** Chame `invoke_subagent(TypeName="coder", Role="Coder", Prompt=...)` passando todos os caminhos explicitamente. O `coder` valida com `suite-cli check-gates` e `mutation-check --fast`, roda apenas testes rápidos focados da subtarefa e retorna JSON com `boundary_checks` (lista das fronteiras/invariantes verificadas ou `[]` se puramente local) e `module_changes_for_sync_and_doc_writer` (sem editar `README.md`).
4. **Sincronizar Módulos, Certificar e Auditar Entrega:** Se houver módulos de produção criados, movidos ou removidos, sincronize `.agents/project.db` via `project_sync_modules` e acione `doc-writer` caso o `README.md` público precise refletir a mudança. Em seguida, avance para `test-engineer` executar a certificação completa (`suite-cli verify --workspace . --conv-id <sub_id>`, garantindo `exit 0` e mutantes mortos) e, em alterações não-triviais (`>= 2` arquivos de produção ou módulo novo), invoque revisão cega (`security-reviewer` e `spec-reviewer`) exigindo `record_review_verdict` (`APPROVED`) sobre o SHA-256 atual.

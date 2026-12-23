---
name: closed-loop-engineering
description: >-
  Manual operacional completo de Engenharia em Loop Fechado SQLite-first (.agents/project.db +
  .agents/project.sql), Rigor Crítico Matemático, instrumento de voo único (tools/dev.py check e
  doctor), 4 perguntas anti-procrastinação, Lotes de Confiança e blindagem anti-reward-hacking.
---

# Engenharia em Loop Fechado (SQLite-First & Rigor Crítico)

Regula especificações verificáveis em `.agents/project.db` + `.agents/project.sql`, **Modo Leve**, papéis estritos, instrumento de voo único, **QA Real / Dogfooding** e revisão adversarial (`spec-reviewer`) com **Rigor Crítico Matemático**.

## 1. Corte Limpo SQLite-First, Modo Leve & Os 5 Movimentos
- **Fonte Única de Verdade (15 Tabelas Canônicas):** Visão, specs, `spec_vision_links`, `spec_dependencies`, `acceptance_criteria`, `decisions`, `modules`, `reachability_gaps`, tarefas DAG, `knowledge_notes` (injetadas via `[PROJECT-NOTES]`/`[PROJECT-NOTES-JIT]`), revisões, `review_verifications` e telemetria `gate_telemetry` (exposta em `workspace_doctor`) vivem em `.agents/project.db` (WAL) + dump `.agents/project.sql`. `README.md` é o único Markdown público (aposentando `specs/`, `docs/ARCHITECTURE.md`, `.agents/context/*.md` e `.tmp/tasks/`).
- **Specs Paralelas (`spec_wave.py`, `max_depth=1`):** Specs disjuntas podem executar em paralelo via Sub-Orchestrators em worktrees `feat/<spec_id>` sob trava física `max_depth=1` compartilhando `.agents/project.db` central (sem conflito em `.agents/project.sql`), com integração em 2 níveis no Topo (merge limpo aprovado exige `verify` integrado; wiring/conflito novo exige `verify` + dupla revisão cega).
- **Modo Leve (`1–3` / `< 4` arquivos):** Tarefas pequenas sem mudança de contrato seguem `Approach` direto (sem spec formal nem `task-manager`), **mantendo obrigatórios** `suite-cli verify` completo e dupla revisão cega nos gatilhos reais do harness (`>= 30` linhas alteradas, configs críticas de runtime, `>= 2` módulos ou módulo novo).
- **Os 5 Movimentos (tarefas não-triviais / `>= 4` arquivos):**
  1. **Condições e Motivos:** Declare invariantes de domínio e *por que* antes do código.
  2. **Alternativas `Rejected`:** Registre descartes em `rejected_alternatives` (`project_upsert_spec`).
  3. **Spec Coesa:** `<= 8` critérios (`domain_scope` único, `vision_item_ids` em `spec_vision_links`), papéis `Role:` estritos (`entity|value|policy|port|adapter|service|controller`), zero `utils`/`helpers` e teto **350L prod / 500L testes**.
  4. **Exemplo Concreto de Uso:** Reimprima o snippet público alterado até aprovação humana.
  5. **Trava `**Decided**` & Escalonamento Fora de Silo:** Decisões gravadas via `project_record_decision(..., status="decided")` são imutáveis sem `approved_by_human=true`; nunca contorne `**Decided**` em silo — escale com evidência ao humano.

## 2. Rigor Crítico Matemático (`spec-reviewer` Hostil Cego & `Stop` Gate)
- **Invocação Cega no Fim da Entrega Macro:** Acione `spec-reviewer` e `security-reviewer` em **revisão cega** passando apenas workspace e `spec_id` (proibido resumo otimista).
- **Validação Física no Disco:** Exige `<= 8` critérios `verified_e2e` (ou `foundation_deferred` + lacuna em `reachability_gaps` apenas em `foundation_scope`), `review_verifications` cobrindo 100% de `criterion`/`vision`/`promise` com `writer_ref != consumer_ref` e `test_ref` observável validados no disco, 0 `reachability_gaps` (`blocking=1`), `modules` sincronizados (`project_sync_modules`), `actual_role == claimed_role` e `evidence` completo.

## 3. Instrumento de Voo (`tools/dev.py`) & Protocolo de QA Real / Dogfooding
- **`tools/dev.py` (`doctor`, `build --if-stale`, `check`):** Valida runtime, integridade SQLite (`PRAGMA integrity_check`/`foreign_key_check`), `mtime` real, `Role:`, 350L/500L, AST Anti-Mock, cobertura AST de imports, links `README.md`, orçamento de velocidade e 100% da suíte sem filtros.
- **QA Real / Dogfooding (obrigatório além dos testes unitários em superfícies executáveis):**
  - **CLI / Entrypoints:** rode `bin/suite-cli smoke-probe --workspace . --json` (ou `--cmd "..."`) em diretório temporário isolado, validando exit code e saída observável sem mutar o workspace.
  - **APIs / Servidores HTTP:** suba em loopback (`127.0.0.1`, porta efêmera), execute requisições HTTP reais de contrato (status, payload, erros) e encerre de forma limpa.
  - **UI Web:** navegue e audite no navegador real via MCP `chrome-devtools` (fluxo de usuário, console sem erros, a11y).
  - **Apps Desktop / Audiogames Acessíveis:** valide teclado, fala e foco reais via MCP `screen-readers-mcp` / NVDA em sandbox isolado (`nvda-sandbox`).

## 4. As 4 Perguntas Anti-Procrastinação & Lotes de Confiança
- **Antes de criar ferramenta interna:** (1) Dá para usar pronto? (2) É gargalo bloqueante comprovado? (3) Escopo e não-escopo escritos? (4) "Pronto" cabe em 1 frase antes do primeiro commit?
- **Lotes (`2 → 1 → 1 → 3 → 4 → 9`), Propriedades & Mutação AST:** Comece em `Lote = 2`, reduza para `1 → 1` após falha e revise toda onda. Exija `@given`/`@icontract` em políticas puras, mutação AST diff-scoped nos 6 papéis concretos (`mutants_survived == 0`) e `diff-coverage >= 80%`.

## 5. Engenharia Defensiva (Ground Truth & Anti-Viés de Teste Verde)
- **Ground Truth Fail-Closed:** Proibido chutar constantes, protocolos ou formatos sem prova (código, doc oficial ou captura real); sem **Ground Truth**, falhe fechado e abra `reachability_gaps`.
- **Anti-Viés de Teste Verde:** Nunca preserve bug comprovado para manter teste antigo/legado; corrija a causa raiz e alinhe o teste (escalonando ao humano se colidir com `**Decided**`). Persista achados laterais em `reachability_gaps` ou `knowledge_notes` no `.agents/project.db`.

## 6. Auditoria Cross-Phase & Forense entre Marcos
- **Rastreio Fora do Diff (`code_intel`) & Paridade de Irmãos:** Ao endurecer contratos (DTO, schema, enum ou validação), rastreie produtores e consumidores **fora do diff** via `code_intel` (`blast_radius`/`repo_map`) e valide paridade de invariantes entre métodos irmãos antes de encerrar a spec.
- **Varredura Forense Multi-Domínio entre Fases/Marcos:** Entre fases ou marcos maiores, execute auditoria forense periódica em paralelo via `skills/context-discovery/scripts/audit_fanout.py` (com `checklist` global e `model="inherit"` em varreduras profundas) para detectar quebras cross-phase, envenenamento de cache, gargalos de streaming e falhas de foco UI.

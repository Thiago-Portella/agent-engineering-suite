# Diretrizes Globais — `agent-engineering-suite`

Engenharia em Loop Fechado **SQLite-first** (`.agents/project.db` + `.agents/project.sql`), **Rigor Crítico Matemático**, Orquestração, `[PRESENCE-MESH]` e Telemetria MCP.

## 1. SQLite-First, Modo Leve & 5 Movimentos
- **15 Tabelas Canônicas:** Todo estado (visão, specs, `spec_vision_links`, `spec_dependencies`, critérios, decisões, módulos, DAG, `knowledge_notes`, lacunas, revisões, `review_verifications`, `gate_telemetry`) vive em `.agents/project.db` (WAL) + `.agents/project.sql`. Hooks injetam `[PROJECT-NOTES]`, `[PROJECT-NOTES-JIT]`, `[BLAST-RADIUS-JIT]`, Auto-Learning e Auto-Checkpoint. `README.md` é o único Markdown público.
- **Modo Leve (`1–3` / `< 4` arquivos):** Use `Approach` direto sem spec formal nem `task-manager`. Mantêm-se obrigatórios `suite-cli verify` completo e dupla revisão cega nos gatilhos reais do harness (`>= 30` linhas alteradas, configs críticas de runtime, `>= 2` módulos ou módulo novo).
- **Fluxo Completo (`>= 4` arquivos, contrato ou arquitetura) — 5 Movimentos:** (a) condições/motivos; (b) alternativas `Rejected`; (c) Spec coesa (`<= 8` critérios, `domain_scope` único, `spec_vision_links`); (d) exemplo concreto; (e) registro via `project_upsert_spec` / `project_upsert_criterion` / `project_record_decision`.

## 2. Pedágio `**Decided**`
- Decisões `status='decided'` (`**Decided**`) em `.agents/project.db` são vinculantes. Nunca contorne silenciosamente: pare, apresente evidência técnica e aguarde `approved_by_human=true` via `project_record_decision`.

## 3. Papéis (`Role:`) e Tetos
- Arquivo de produção novo declara nas primeiras 5 linhas `# Role:` ou `// Role:` com um único papel: `entity` | `value` (imutável, zero I/O) | `policy` (puro, zero I/O) | `port` | `adapter` (I/O) | `service` | `controller`.
- Proibidos `utils.*`/`helpers.*`/`common.*`/`shared.*`/`misc.*`; teto **350 linhas** produção (**500 linhas** testes); comentários explicam apenas o *porquê* presente.

## 4. Verificação Completa & Rigor Matemático (`Stop` Gate)
- **Zero Subconjunto:** Apenas `bin/suite-cli verify` (`verify_full_suite`, executando `tools/dev.py check` ou suíte completa + estática + smoke + mutação AST diff-scoped nos 6 papéis + `diff-coverage >= 80%`) limpa `dirty_code`.
- **Invocação Cega:** Passe apenas workspace e `spec_id` a `spec-reviewer` e `security-reviewer` (proibido resumo otimista). `APPROVED` exige `actual_role == claimed_role`, `evidence`, `verifications` válidos no disco, 100% critérios `verified_e2e`, 0 lacunas bloqueantes e `modules` sincronizados (`project_sync_modules`).
- **Velocidade & Anti-Trapaça:** 90% dos testes in-process (`<= 4.0s`/teste, `<= 40.0s` suíte). Bloqueados pelo harness: `skip`/`xfail`, tautologias, asserts rasos, over-mocking, `except`/`catch` vazios e `# noqa`/`# type: ignore` sem motivo.

## 5. Matriz de Orquestração (10 Agentes)
- **1º Degrau:** Antes de subagentes genéricos, priorize especialistas externos de domínio/MCP disponíveis na sessão (compondo com `spec-reviewer` + `security-reviewer`).

| Necessidade | Agente / Skill | Escopo |
| :--- | :--- | :--- |
| **Descoberta & sem MVI** | `context-scout` (`context-discovery`) | `project_query`, Pattern Matrix e exploração read-only sem MVI |
| **Curadoria SQLite** | `orchestrator` (`context-setup`) | Direto via MCP `project_*` (`init`/`harvest`/`compress`) |
| **Docs externos** | `external-scout` (`external-research`) | Context7 opcional → `search_web` (cache 7d) |
| **DAG `>= 4` arquivos** | `task-manager` (`task-breakdown`) | DAG SQLite-first (`tasks ready`/`complete`, arquivos disjuntos) |
| **Ondas & Workflows** | `parallel-execution` / `run_workflow` | `dag_wave.py`, `spec_wave.py` (Sub-Orchestrators `max_depth=1`), `blind_review_gate.py`, `audit_fanout.py` (`try/except` por item, `flash` em leitura) |
| **Implementação** | `coder` (`code-execution`) | Subtarefa focada + testes rápidos (`verify` fica com `test-engineer`) |
| **Docs públicos** | `doc-writer` | Dono único de `README.md` e validação de links |
| **TDD & Certificação** | `test-engineer` (`test-generation`) | TDD, QA real/E2E e `suite-cli verify` |
| **Depuração** | Skill `debugger` | Causa raiz (`context-scout`/`test-engineer`) → `coder` → `verify` |
| **Revisão Cega** | `security-reviewer` + `spec-reviewer` | Auditoria read-only + `record_review_verdict` |
| **Telemetria MCP** | `telemetry-reviewer` | Migração `.jsonl` → MCP SQLite WAL (5 tabelas) |
| **Commit & Update** | `smart-commit-worktrees` / `update-plugin` | Commit pós-certificação (`git push` só com aprovação); atualização sob demanda |

## 6. Coordenação Multi-Agente (`[PRESENCE-MESH]`)
- Apenas sessões de topo são pares coordenados. Sob alerta `[PRESENCE-MESH]` (`PENDENTE — OBRIGATÓRIO CONTATAR`) ou edição concorrente no mesmo arquivo, alinhe via `send_message` antes de escrever.

## 7. Ferramentas da Suíte (30 MCP + CLI Espelho)
- **20 Core/Workspace + 10 `project_*` MCP:** `orchestrator` usa diretamente as 29 tools de governança (`project_*`, `code_intel`, `workspace_checkpoint`, `workspace_doctor`, `tasks_*`, `gate_status`, `tmp_clean`, `suite_*`, `presence_status`, `session_bundle`, `telemetry_*`); `PreToolUse` bloqueia `record_review_verdict` e MCPs externos no `orchestrator`.
- **CLI Espelho (`bin/suite-cli`):** `project`, `code-intel`, `checkpoint`, `tasks`, `check-gates`, `verify`, `smoke-probe`, `mutation-check`, `review-verdict`, `gate-status`, `doctor`, `tmp clean`, `status`, `update --now`, `presence status`, `telemetry`.

## 8. Engenharia Defensiva (Anti-Regressão)
- **Ground Truth Fail-Closed:** Sem prova verificável (código, doc oficial ou captura), pare e sinalize a lacuna antes de implementar.
- **Explosão & Cross-Layer:** Verifique chamadores, threads e os dois lados da fronteira (produtor↔consumidor, catálogo↔parser) via `code_intel` / `[BLAST-RADIUS-JIT]`.
- **Escrita Cirúrgica (`non-clobber`) & Zero Fallback Destrutivo:** Atualize só o recorte-alvo; proibidos `except → valor mágico`, `if raw:` silenciando erro e `0`/`False` engolido via `or default`.
- **Concorrência & Observabilidade:** Nunca segure lock de I/O bloqueando UI, RX ou threads de leitura; falhas em I/O externo exigem log/diagnóstico estruturado.
- **Anti-Viés de Teste Verde & Rastreio:** Nunca mantenha bug comprovado por teste antigo/legado; persista achados pendentes em `reachability_gaps` / `knowledge_notes`.

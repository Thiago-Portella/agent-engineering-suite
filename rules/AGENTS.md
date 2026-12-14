# Diretrizes Globais Unificadas — `agent-engineering-suite`

Diretrizes ativas sempre que o plugin `agent-engineering-suite` estiver habilitado: Engenharia em Loop Fechado **SQLite-first** (`.agents/project.db` + `.agents/project.sql`), **Rigor Crítico Matemático**, Orquestração, Coordenação Multi-Agente (`[PRESENCE-MESH]`) e Servidores MCP de Telemetria.

## 1. Corte Limpo SQLite-First & Os 5 Movimentos Antes do Código
- **Fonte Única de Verdade (14 Tabelas Canônicas):** Todo estado de projeto (visão, specs, `spec_vision_links`, critérios, decisões, módulos, tarefas DAG, notas `knowledge_notes`, lacunas, revisões, `review_verifications` e **`gate_telemetry`** — telemetria determinística de bloqueios dos gates exposta no `workspace_doctor`) vive em `.agents/project.db` (SQLite WAL, no `.gitignore`) com dump determinístico `.agents/project.sql` versionado no Git. No `SessionStart`, o hook re-injeta ativamente as notas globais prioritárias de `knowledge_notes` (`[PROJECT-NOTES]`), e no `PreToolUse` (`read_file`/`edit_file`/`write_file`) injeta notas contextuais por `path_globs` (`[PROJECT-NOTES-JIT]`) no máximo 1x/sessão. `README.md` é o único Markdown público mantido (aposentando `specs/`, `docs/ARCHITECTURE.md`, `.agents/context/*.md` e `.tmp/tasks/`).
- Em tarefas não-triviais (nova feature, mudança de contrato, arquitetura ou `>= 2` módulos), execute antes de codar: **(a) Condições e Motivos** no domínio; **(b) Alternativas `Rejected`** (`rejected_alternatives` na spec); **(c) Plano Explícito** em **Spec coesa (`<= 8` critérios**, `domain_scope` único e `vision_item_ids` vinculados em `spec_vision_links`, salvo decisão humana); **(d) Exemplo Concreto de Uso** até aprovação humana; **(e) Registro Estruturado** via `project_upsert_spec` / `project_upsert_criterion` / `project_record_decision`.

## 2. Pedágio `**Decided**` (Decisões Congeladas)
- Decisões registradas com `status='decided'` (`**Decided**`) em `decisions` (`.agents/project.db`) são vinculantes e imutáveis sem `approved_by_human=true`.
- É proibido reabrir ou contornar um `**Decided**` silenciosamente; para alterar, pare, apresente evidência técnica, aguarde aprovação humana explícita e registre via `project_record_decision(..., approved_by_human=true)`.

## 3. Vocabulário Estrito de Papéis (`Role:`) e Teto de 250 Linhas
- Todo arquivo de produção novo declara nas primeiras 5 linhas um único papel: `// Role:` ou `# Role:` seguido de `entity | value | policy | port | adapter | service | controller`.
- **Fronteiras:** `entity` (identidade + invariantes); `value` (imutável por valor, zero I/O); `policy` (regra pura determinística, zero estado mutável e zero I/O: `os`, `sys`, `subprocess`, `sqlite3`, `fs`, `net/http`, `open()`); `port` (protocolo/interface); `adapter` (I/O concreto); `service` (orquestra casos de uso); `controller` (entrada fina).
- **Proibições e Tetos:** Proibidos módulos `utils.*`, `helpers.*`, `common.*`, `shared.*` e `misc.*`. Arquivos novos de produção têm no máximo **250 linhas**. Comentários explicam apenas o *porquê* presente (zero histórico de PR/diff).

## 4. Verificação Completa, Rigor Crítico Matemático & Anti-Reward-Hacking
- **Zero Subconjunto / Zero Falso-Verde:** Nunca encerre validando apenas testes filtrados (`-k`, `-t`, `--filter`). Após a última edição, apenas `bin/suite-cli verify` (`verify_full_suite` via MCP) limpa `dirty_code`, executando `project_meta.verify_cmd` (ex.: `tools/dev.py check`) ou a suíte completa da stack e bloqueando zero-test pass (comandos diretos como `pytest`/`npm test`/`cargo test` no terminal não limpam `dirty_code`).
- **Rigor Crítico Matemático no `Stop` Gate:**
  - **Invocação Cega & Auditor Hostil:** Ao acionar `spec-reviewer` ou `security-reviewer`, é **proibido** enviar resumo otimista (*"tudo verde / confirme"*); passe apenas workspace e `spec_id`. `spec-reviewer` audita do zero para tentar reprovar e só emite `APPROVED` com `actual_role == claimed_role` e `evidence` obrigatório (`reachability`, `orphans_checked=true`, `vision_alignment`, `e2e_evidence`).
  - **Tabela `review_verifications` com Validação Física no Disco:** Todo `APPROVED` exige `verifications=[...]` no `record_review_verdict` cobrindo 100% dos critérios (`kind='criterion'`), itens vinculados em `spec_vision_links` (`kind='vision'`) e promessas críticas (`kind='promise'`), com `arquivo:linha` reais no disco, `writer_ref != consumer_ref`, `test_ref` de efeito observável e simplificações bloqueadas sem lacuna aberta em `reachability_gaps` ou decisão humana (`decisions`).
  - **Spec Coesa (`<= 8` Critérios) & Critérios E2E:** Specs ativas respeitam o teto de **8 critérios** (salvo decisão humana), com 100% dos critérios (`acceptance_criteria`) em `verified_e2e` (ou `foundation_deferred` com lacuna aberta em `reachability_gaps` apenas se `scope_kind='foundation_scope'`) e **0 lacunas** `blocking=1` abertas.
  - Módulos de produção em disco devem estar sincronizados na tabela `modules` (`project_sync_modules`), `policy`/`value` Python passam por mutação AST em `verify` e links Markdown relativos de `README.md` devem ser 100% válidos (`tools/dev.py check`).
- **Pirâmide de Velocidade e Anti-Trapaça:** Mantenha 90% dos testes (`policy`/`value`/`entity`/`service`) 100% in-process (`< 20ms`, zero subprocessos pesados e zero `time.sleep >= 0.5s`), `max_examples=20` localmente e teto `<= 4.0s`/teste (`<= 25.0s` suíte). Bloqueados: `skip`/`xfail`/`it.skip`/`#[ignore]`/`t.Skip`, teste sem asserção, `assert True`, redução de asserts, `except`/`catch` vazio e `# type: ignore`/`# noqa` sem código/motivo.

## 5. Matriz de Orquestração e Governança Estruturada

- **Prioridade Dinâmica (1º Degrau):** Antes de acionar subagentes genéricos da tabela abaixo, inspecione os especialistas externos de domínio/MCP disponíveis na sessão e priorize qualquer especialista compatível com a tarefa (compondo-o com `spec-reviewer` + `security-reviewer` no fechamento).

| Necessidade | Subagente / Skill | Quando Acionar |
| :--- | :--- | :--- |
| **Descoberta SQLite & exploração sem MVI** | `context-scout` (`context-discovery`) | Consulta `project_query` em `.agents/project.db`, Pattern Matrix e exploração read-only focada sem MVI/banco |
| **Curadoria do Banco de Projeto** | `orchestrator` via MCP `project_*` (`context-setup`) | `project_init`, `project_record_decision`, `project_upsert_note`, `project_sync_modules`, `project_migrate_legacy` (e `init`/`harvest`/`compress`) |
| **Docs de APIs externas** | `external-scout` (`external-research`) | Antes de codar contra libs externas (Context7 MCP opcional → `search_web`, cache 7 dias em `.tmp/external-context/`) |
| **Quebra em subtarefas e fila DAG** | `task-manager` (`task-breakdown`) | Entregas `>= 4` arquivos com DAG SQLite-first (`tasks`/`task_dependencies` em `.agents/project.db`), Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`) e `tasks ready`/`tasks complete` |
| **Ondas paralelas** | Skill `parallel-execution` | Lotes `tasks ready` (via `task-manager` ou MCP) com arquivos disjuntos, múltiplos `coder`s simultâneos (`dag_wave.py` via `run_workflow` ou `invoke_subagent`) e barreira por onda |
| **Workflows Nativos (`run_workflow`)** | `ScriptPath` (`dag_wave.py`, `blind_review_gate.py`, `audit_fanout.py`) | Fan-out determinístico (`N >= 3` itens independentes ou pipelines 2+ fases), Invocação Cega mecânica e leitura em leque com `model="flash"`, sempre com `try/except` por item contra *fail-fast* em `parallel()` |
| **Implementação focada** | `coder` (`code-execution`) | Subtarefas atômicas de produção + testes rápidos (consulta `suite-cli project query` e sinaliza módulos para `project_sync_modules` / `doc-writer`; `verify` fica com `test-engineer`) |
| **Documentação pública** | `doc-writer` | Dono único de `README.md` público, guias acessíveis e validação de links Markdown |
| **TDD e suíte completa** | `test-engineer` (`test-generation`) | Testes determinísticos (positivo, negativo, borda, propriedades, E2E real) e `suite-cli verify` |
| **Depuração sistemática** | Skill `debugger` | Causa raiz em 4 fases: `context-scout`/`test-engineer` → `coder` (patch mínimo) → `test-engineer` (regressão + `verify`) |
| **Auditoria de Segurança** | `security-reviewer` (`security-review`) | Revisão read-only (`project_query` somente-leitura) com `record_review_verdict` em mudanças não-triviais |
| **Auditoria Adversarial de Spec** | `spec-reviewer` | Auditor hostil cego (só workspace + `spec_id`) via `project_query` com `record_review_verdict`, `evidence` + `verifications` validados no disco |
| **Telemetria MCP** | `telemetry-reviewer` (`mcp-telemetry-architect`) | Migração `.jsonl`/monolitos ou servidores MCP SQLite WAL (5 tabelas) |
| **Commit pós-certificação & Worktrees** | Skill `smart-commit-worktrees` | Conventional Commit automático via `coder` após `verify` + `APPROVED`, confirmação humana só antes de `git push`, `git worktree` sob conflito |
| **Atualizar suíte** | Skill `update-plugin` (`/update-plugin`) | Atualização sob demanda via Git + `$PLUGIN_DATA/.venv` (sob `orchestrator`, delegada a `coder` ou `test-engineer`) |

## 6. Protocolo de Coordenação Multi-Agente (`[PRESENCE-MESH]`)
- Apenas sessões de topo independentes atuam como pares coordenados; subagentes herdam `root_session_id` e `agent_role` do pai.
- Ao receber alerta `[PRESENCE-MESH]` com `PENDENTE — OBRIGATÓRIO CONTATAR` no mesmo workspace, envie `send_message` identificando seu ID, tarefa e arquivos antes da primeira escrita; se outro chat de topo editou recentemente o mesmo arquivo, alinhe citando o nome do arquivo antes de editá-lo.

## 7. Ferramentas Utilitárias da Suíte (30 MCP Nativas + CLI Espelho)
- **20 Ferramentas Core & Workspace MCP (`agent-engineering-suite`):** `suite_status`, `suite_update`, `presence_status`, `check_code_gates`, `verify_full_suite`, `record_review_verdict`, `gate_status`, `run_mutation_check`, `tasks_status`, `tasks_ready`, `tasks_complete`, `tmp_clean`, `workspace_doctor`, `session_bundle`, `code_intel` (`repo_map`/`blast_radius`), `workspace_checkpoint` (`save`/`list`/`rewind`/`worktree_*`), `telemetry_scan`, `telemetry_migrate_jsonl`, `telemetry_verify`, `telemetry_register_plugin`.
- **10 Ferramentas de Projeto SQLite-First MCP:** `project_init`, `project_query`, `project_upsert_vision`, `project_upsert_spec`, `project_upsert_criterion`, `project_record_decision`, `project_upsert_gap`, `project_sync_modules`, `project_upsert_note`, `project_migrate_legacy`.
- **Governança Direta & Sessões Automáticas:** O `orchestrator` usa diretamente as **29/30 ferramentas MCP de governança** da própria suíte, enquanto `PreToolUse` bloqueia fisicamente `record_review_verdict` (exclusivo de revisores com `actual_role == claimed_role`) e todos os servidores MCP externos; a trilha `.tmp/sessions/` é gerida automaticamente pelos hooks.
- **Via CLI Espelho (`bin/suite-cli` / `bin\suite-cli.cmd`):** `status`, `update --now`, `presence status`, `check-gates`, `verify`, `review-verdict`, `gate-status`, `mutation-check`, `code-intel`, `checkpoint save|list|rewind|worktree-ensure|worktree-list|worktree-remove`, `tasks status|ready|complete`, `tmp clean`, `doctor`, `session init|update|close`, `telemetry scan|migrate-jsonl|verify|register-plugin` e `project init|query|upsert-vision|upsert-spec|upsert-criterion|record-decision|upsert-gap|sync-modules|upsert-note|migrate-legacy`.

## 8. Engenharia Defensiva (Anti-Regressão)
- **Ground Truth Fail-Closed:** Nunca chute constantes, IDs, contratos ou protocolos externos sem fonte comprovada (código real, doc oficial ou captura); sem prova, pare e sinalize a lacuna antes de implementar.
- **Raio de Explosão & Fronteiras Cross-Layer:** Antes de editar qualquer símbolo ou esquema, verifique chamadores, threads e o outro lado da fronteira (produtor↔consumidor, catálogo↔parser, manifest↔runtime) usando `code_intel` (`repo_map`/`blast_radius`).
- **Escrita Cirúrgica & Zero Fallback Destrutivo:** Atualize apenas o campo-alvo sem sobrescrever campos irmãos (`non-clobber`); proibidos `except → valor mágico`, silenciar `if raw:` alegando sucesso e engolir `0`/`False` via `or default`.
- **Concorrência & Observabilidade:** Locks longos de I/O nunca compartilham bloqueio com UI, RX ou threads de leitura; toda fronteira de I/O externo exige log/diagnóstico estruturado em falhas.
- **Anti-Viés de Teste Verde & Rastreio:** É proibido manter bug comprovado para não quebrar teste antigo/legado (corrija o bug e atualize o teste com justificativa); persista achados não corrigidos imediatamente em `reachability_gaps` / `knowledge_notes`.

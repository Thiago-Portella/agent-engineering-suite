# Agent Engineering Suite (`agent-engineering-suite`)

Suíte generalista unificada e multiplataforma (Windows, Linux e macOS) para engenharia assistida por agentes no Antigravity, consolidando em um único pacote versionado:

- **Corte Limpo SQLite-First (`.agents/project.db` + `.agents/project.sql` — 14 Tabelas Canônicas):** Todo estado estruturado de projeto (visão, specs coesas de `<= 8` critérios, vínculos `spec_vision_links`, critérios de aceitação, decisões `**Decided**`, catálogo real de módulos, tarefas DAG, lacunas de alcançabilidade, notas de conhecimento com memória ativa global `[PROJECT-NOTES]` no `SessionStart` (`injectSteps`) e JIT por glob `[PROJECT-NOTES-JIT]` coletado no `PreToolUse` e entregue via `injectSteps` no `PreInvocation`, revisões, verificações linha a linha `review_verifications` e telemetria agregada determinística de bloqueios dos gates em `gate_telemetry`, gravada em SQLite WAL sem re-exportar `.agents/project.sql` a cada bloqueio e exposta no `workspace_doctor`) vive em `.agents/project.db` (SQLite WAL no `.gitignore`) com dump determinístico `.agents/project.sql` versionado no Git, com curadoria conduzida diretamente pelo `orchestrator` via ferramentas MCP `project_*` e skill `context-setup`. Backlog planejado em `status='draft'` não bloqueia o `Stop` gate quando não há spec ativa. `README.md` é o único Markdown público mantido (aposentando `specs/`, `docs/ARCHITECTURE.md`, `.agents/context/*.md` e `.tmp/tasks/`).
- **Rigor Crítico Matemático, Auditoria Hostil Cega & Validação Física Linha a Linha:** Acionado sob **Invocação Cega** (apenas workspace + `spec_id`, sem resumo otimista), o `spec-reviewer` audita o checklist adversarial de 10 pontos via `project_query` somente-leitura procurando promessas sem consumidor real, variáveis write-only, testes de flag interna e simplificações frente à visão. Todo `APPROVED` exige `actual_role == claimed_role`, `evidence` estruturado obrigatório (`reachability`, `orphans_checked=true`, `vision_alignment`, `e2e_evidence`) e tabela `review_verifications` cobrindo 100% dos critérios, `spec_vision_links` e promessas críticas com validação física no disco (`arquivo:linha` reais, `writer_ref != consumer_ref`, `test_ref` de efeito observável e zero simplificações sem lacuna ou decisão humana). Na governança multi-fase, `validate_and_record_project_review` isola critérios, links, coesão (`<= 8` critérios) e lacunas estritamente ao `spec_id` auditado, enquanto a separação `prod_files_digest` vs `files_digest` (preservando `PRESENCE_SCHEMA_VERSION = 4`) mantém o `APPROVED` do `security-reviewer` em ajustes exclusivos em `tests/`, re-auditando apenas o `spec-reviewer`. O `Stop` Gate exige Specs coesas (`<= 8` critérios salvo decisão humana), 100% dos critérios ativos em `verified_e2e` (ou `foundation_deferred` com lacuna aberta em `foundation_scope`), 0 lacunas `blocking=1`, decisões `decided` imutáveis sem `approved_by_human=true` e tabela `modules` sincronizada com o disco.
- **Engenharia em Loop Fechado, Modo Leve, Dieta Cognitiva & Orquestração:** Os 5 Movimentos para entregas completas (`>= 4` arquivos), **Modo Leve (`1–3` / `< 4` arquivos)** com `Approach` direto sem cerimônia de spec formal nem `task-manager`, vocabulário estrito de papéis (`Role:`), limite de **350 linhas** em produção e **500 linhas** em testes, **Dieta Cognitiva de Prompts** com trava mecânica de bytes UTF-8 e validador de links Markdown no instrumento de voo único (`tools/dev.py check`), **Protocolo de QA Real / Dogfooding** em 4 superfícies executáveis, **10 agentes especialistas** (incluindo `doc-writer`) e **15 skills** (incluindo `context-setup`, `parallel-execution`, `update-plugin` e `smart-commit-worktrees`).
- **Governança de Orquestração & Execução Paralela em Ondas:** Acesso MCP direto no `orchestrator` limitado por allowlist física a **29/30 ferramentas** da suíte (19 core/workspace + 10 `project_*`, bloqueando `record_review_verdict` e MCPs externos), curadoria direta do banco `.agents/project.db` (via `project_*` / skill `context-setup`), descoberta determinística de ondas paralelas disjuntas sobre o DAG SQLite-first (`tasks_status`, `tasks_ready`, `tasks_complete`), diagnóstico integrado (`workspace_doctor`), trilha auditável automática de sessões (`session_bundle` em `.tmp/sessions/`), limpeza segura de artefatos, checkpoints e worktrees expirados (`tmp_clean`) e Conventional Commit pós-certificação (`smart-commit-worktrees`).
- **Checkpointing & Rewind Transacional (`workspace_checkpoint` / `bin/suite-cli checkpoint`):** Snapshots Git isolados via índice temporário em `refs/suite-checkpoints/<sessao>/<id>` sem tocar `HEAD`, `git log` nem `git stash` — incluindo **Auto-Checkpoint silencioso** (`refs/suite-checkpoints/<sessao>/auto-session`, 1x por sessão/repositório com teto de `<= 20` refs) antes da 1ª edição em arquivo existente —, restauração reversível (`rewind`) com *safety-checkpoint* automático e modo `dry_run`, além de expurgo seguro de refs e worktrees expirados integrado ao `tmp_clean` (protegendo sessões ativas).
- **Telemetria de Eficácia (`efficacy_telemetry`) no `workspace_doctor` / `bin/suite-cli doctor`:** Derivada diretamente das tabelas existentes `review_audits`, `reachability_gaps`, `gate_telemetry` e `knowledge_notes` (sem tabela nova nem ferramenta MCP adicional, em modo somente-leitura sem criar `.agents/` quando ausente), reporta specs auditadas (`specs_audited`), taxa de aprovação na 1ª revisão por revisor (`first_pass_approval_rate`), rodadas médias por spec (`avg_review_rounds_per_spec`), top bloqueios de gates (`top_gate_blocks`), lacunas bloqueantes (`blocking_gaps`), recomendações acionáveis (`recommendations`) e métricas de automação (`automation_metrics`: `auto_learned_notes`, `scoped_jit_notes`, `auto_checkpoints` e `static_and_rigor_blocks`).
- **Inteligência Estrutural Multi-Stack (`code_intel` / `bin/suite-cli code-intel`) & Auto `[BLAST-RADIUS-JIT]`:** Ferramenta somente-leitura com dois modos — `repo_map` (mapa compacto de símbolos via `tree-sitter` para Python, TypeScript/JavaScript, Kotlin/Java, Rust, Go, C#, C/C++ e extrator `.nvgt`, ranqueado por centralidade e `focus_paths`) e `blast_radius` (definidores, chamadores de código e referências *cross-boundary* em `JSON`, `XML`, `YAML` e `TOML`) — com cache incremental fora do repositório em `$PLUGIN_DATA/code_intel_cache/` (mantendo a árvore Git limpa) que também alimenta a coleta automática `[BLAST-RADIUS-JIT]` de alto sinal no `PreToolUse` antes da 1ª edição de arquivos de código de produção existentes (pulando arquivos de teste sem consumir deduplicação e filtrando dunders, helpers privados e métodos genéricos ruidosos; `<= 12` refs externas, `< 80ms` em cache quente, 1x/arquivo/sessão, *fail-open*) com entrega via fila SQLite WAL drenada no `PreInvocation` (`injectSteps`).
- **Memória Ativa JIT (`knowledge_notes.path_globs` & `[PROJECT-NOTES-JIT]`) + Auto-Learning de Revisões:** Notas escopadas por caminho/glob gravadas via `project_upsert_note(..., path_globs=[...])` ou `bin/suite-cli project upsert-note --path-globs ...` — bem como notas `pitfall` (`auto-reject-*`) destiladas automaticamente com redação de segredos e filtro de artefatos de build/binários em revisões `REJECTED` que citam caminhos concretos do workspace — são coletadas automaticamente no máximo 1 vez por sessão no `PreToolUse` (`read_file`, `edit_file` e `write_file`) e entregues via fila SQLite WAL drenada no `PreInvocation` (`injectSteps`), complementando as notas globais `[PROJECT-NOTES]` do `SessionStart` (`injectSteps`).
- **Workflows Nativos (`run_workflow` via `ScriptPath`) & Fan-Out Seguro:** Quatro workflows prontos distribuídos nas skills — `dag_wave.py` (ondas paralelas disjuntas de `coder`), `blind_review_gate.py` (**Invocação Cega mecânica** em Python disparando `spec-reviewer` ∥ `security-reviewer`), `audit_fanout.py` (auditoria em leque com `model="flash"` default sobrescrevível) e [`eval_fanout.py`](skills/closed-loop-engineering/scripts/eval_fanout.py) (execução paralela dos 7 cenários comportamentais de eval) — além de diretrizes para tarefas de usuário (`N >= 3` itens independentes ou pipelines de 2+ fases) sempre com `try/except` por item contra *fail-fast* em `parallel()` e saída em JSON Schema tipado.
- **Harness de Evals Comportamentais Reais (CLI-Only Sob Demanda):** Avalia comportamento real de agentes contra **7 padrões de bug reais** (`ground_truth_guess`, `cross_layer_drift`, `destructive_clobber`, `silent_fallback`, `lock_io_contention`, `green_test_bias` e `unobserved_io_boundary`) via `bin/suite-cli eval-run` / `bin/suite-cli eval-score` e [`skills/closed-loop-engineering/scripts/eval_fanout.py`](skills/closed-loop-engineering/scripts/eval_fanout.py), com mini-repos em `$PLUGIN_DATA/eval_runs/<run_id>/` e scorecards em JSON + Markdown em `$PLUGIN_DATA/eval_scorecards/` (100% fora do Git e com zero chamadas LLM reais em `tools/dev.py check`).
- **Coordenação Multi-Agente (`[PRESENCE-MESH]`), Auto-Worktree, Binding Autoritativo & Contrato `protojson`:** Prevenção determinística de colisão de arquivos entre sessões paralelas de topo em SQLite WAL, com provisionamento automático de `git worktree` isolado em `$PLUGIN_DATA/worktrees/` pelo `PreToolUse` sob colisão de escrita entre chats de topo no mesmo repositório Git (degradando graciosamente fora de repositórios Git). Para `run_workflow`/`swarm` e `invoke_subagent` paralelo, os hooks mantêm o pool elástico (`>= 32` slots) e `async_wait` ativos sem limpeza prematura e resolvem **binding autoritativo** de papéis via `task-*.log` (`run_workflow`) e `transcript.jsonl` (`invoke_subagent` paralelo, sem corrida FIFO), vinculando filhos à árvore pai (`root_session_id`) sem gerar falso peer `[PRESENCE-MESH]` (mantendo 100% do isolamento de chats humanos independentes de topo) e preservando `actual_role`, sandbox somente-leitura e `record_review_verdict` blindados, sob conformidade estrita `protojson` nos 5 hooks.
- **Zero-Bug Gates Multi-Stack, Anti-Falso-Verde, `dirty_code` & `Stop` Gate Sem Brechas:** AST Guard nativo em Python (incluindo **AST Anti-Mock & Anti-Shallow-Assert** em `test_rigor_policy.py` contra tautologias, funções 100% rasas, over-mocking e *self-canceling SUT mocking*, além de **Red-Green Lock calibrado** em `python_ast_guard.py`) e inspeção multi-linguagem (`TypeScript/JavaScript`, `Rust`, `Go`, `C#`), validação pós-execução via `PostToolUse` sem válvula de escape, **cobertura AST real de imports** (`find_untested_modules_ast`) para novos módulos Python, **mutação AST diff-scoped nos 6 papéis concretos** (`policy`, `value`, `entity`, `service`, `adapter`, `controller`) e **`diff-coverage >= 80%`** via stdlib (`diff_coverage_adapter.py`). Além de código-fonte, arquivos de contrato/runtime/UI (`.json`, `.yaml`, `.yml`, `.toml`, `.sql`, `.html`, `.css`, `.sh`, `.ps1`, `.cmd`, `.bat`, `Dockerfile`, `Makefile`) marcam `dirty_code` (exigindo `verify`) sem disparar falso bloqueio de `# Role:` (Gate U7), mantendo `.md` puro fora de `dirty_code`. Sob acoplamento SHA-256, a revisão cega dupla (`spec-reviewer` + `security-reviewer`) dispara em módulo novo, `>= 2` arquivos, caminhos sensíveis, configs críticas de runtime (`hooks.json`, `plugin.json`, `package.json`, `pyproject.toml`, `mcp_config.json`, `.sql`), entrypoints/tools com lógica e edições substanciais (`>= 30` linhas em um único arquivo), enquanto o modo leve sem spec ativa nem rascunho (`draft`) dispensa cerimônia burocrática desnecessária.
- **Análise Estática/Build Ultra-Estrita no Repositório Inteiro, Estágio `smoke` Real & `smoke-probe` Isolado:** `bin/suite-cli verify` (`verify_full_suite`) e `tools/dev.py check` auto-detectam e executam análise estática/build em 100% do repositório por stack (`ruff check --no-cache` + `mypy`/`pyright`, `tsc --noEmit` + `eslint` + `npm run build`, `cargo clippy`/`check`, `go vet ./...`, `nvgt -c`) ou `project_meta.static_check_cmd`, bloqueando o `verify` em qualquer erro (com [`ruff.toml`](ruff.toml) zerado no próprio plugin e caches fora da árvore Git). O `verify` executa ainda um estágio `smoke` real fora de mocks (`project_meta.smoke_cmd` ou auto-detecção de CLI/build/entrypoint) em diretório temporário isolado, persistindo `static_passed`, `smoke_passed` e `smoke_cmd` no `verify_receipt`. O subcomando CLI-only `bin/suite-cli smoke-probe` é liberado no sandbox somente-leitura de revisores (incluindo CLIs de projeto `python -m <pkg>.<cli|main|__main__|app|smoke|doctor|check>` com argumentos somente-leitura seguros, bloqueando stdlib/`pip`/flags mutáveis/traversal) para testar o comportamento real em runtime sem gravar no workspace.
- **Sandbox Somente-Leitura & Ergonomia CLI/MCP ([`readonly_command_policy.py`](src/suite/policies/readonly_command_policy.py)):** Política pura *fail-closed* para revisores e `context-scout` com suporte seguro a `git -C <repo>` (flags RO pós-subcomando em `status|diff|log|show|rev-parse` e `git ls-files` liberado bloqueando `--exclude-from`, `--exclude-per-directory`, `-X` e traversal `..`, mantendo `-c`/RCE bloqueados), `rg`/`grep` com `|` em regex cotada, `Get-Item`, pipes PowerShell estritamente RO (`Select-Object`/`Format-Table`/`Measure-Object`/`Sort-Object` sem `{}`/`$()`/redirecionamento), `suite-cli doctor` e dica acionável de `b64:` / `python -m suite.controllers.suite_cli` em launchers `.cmd` no Windows; na governança, `project query --sql` e `review-verdict --summary` aceitam `b64:<base64_utf8>`, `check-gates` aceita `--workspace` opcional, `gate-status` auto-resolve sessão raiz ativa única (`resolved_from` / `conv_id_warning`), `project_upsert_criterion` aplica patch parcial *non-clobber* e `project_query` inclui diagnóstico automático de tabelas/colunas reais em erros SQL.
- **Proteção Anti-Downgrade SQLite, Export `.sha256` No-Op, Hooks Diretos & IPC Rápido:** `.agents/project.sql` grava `user_version` no cabeçalho (`PROJECT_DB_USER_VERSION == 13`, pulando a reescrita de `.sha256` quando `export_deterministic_sql` detecta conteúdo idêntico) e o armazenamento SQLite aplica trava *fail-closed* impedindo downgrade silencioso por daemons MCP/IPC antigos em RAM. [`hooks.json`](hooks.json) usa comando polyglot cross-platform direto para [`bin/run-hook.cmd`](bin/run-hook.cmd) / [`bin/run-hook`](bin/run-hook) (eliminando `git.exe+sh.exe` no Windows sem criar `nul` e sem forks `dirname`/`pwd`/`tr`), enquanto o cliente IPC ([`hook_ipc_adapter.py`](src/suite/adapters/hook_ipc_adapter.py), [`hook_ipc_service.py`](src/suite/services/hook_ipc_service.py) e [`hook_dispatcher.py`](src/suite/controllers/hook_dispatcher.py)) aplica lazy imports PEP 562 para evitar *cold-start* de `lifecycle_service` e `hook_ipc.json` valida `src_root`, `schema_user_version` e `code_fingerprint` via `os.scandir` recursivo com janela TTL (`3.0s`) segura em rajadas (fallback local imediato em `stale_server`).
- **Arquiteto de Telemetria MCP:** Radiografia automática, migração `.jsonl` -> SQLite WAL (5 tabelas + 4 índices) e revisão supervisionada por Duplo Gatilho.
- **Runtime Isolado, Auto-Reparo & Invisibilidade Total:** `.venv` gerenciada e auto-reparável (`ensurepip`) fora do repositório (`$PLUGIN_DATA/.venv`), subprocessos 100% silenciosos no Windows (`CREATE_NO_WINDOW` + `SW_HIDE`, zero janela visível) e atualização em background a cada 24h via `git fetch` + `git pull --ff-only`.
- **`.venv` PEP-405 do Projeto Alvo & Guarda MCP `$PLUGIN_ROOT`:** `diff-coverage >= 80%`, mutação AST diff-scoped, `run_mutation_check(workspace=...)` / `mutation-check --workspace` (com contenção anti-traversal) e [`smoke_probe_adapter.py`](src/suite/adapters/smoke_probe_adapter.py) (resolvendo `python` nu via `resolve_project_venv_python` com `allow_project_venv=True`) detectam e executam automaticamente no `.venv`/`venv` PEP-405 validado do projeto alvo (`pyvenv.cfg` com `home=`/`version=`, sem symlink escape nem executáveis arbitrários), sem degradação silenciosa por falta de dependências no `.venv` do plugin. No servidor MCP, chamadas mutáveis sem `workspace` explícito que resolveriam para `$PLUGIN_ROOT` são bloqueadas (*fail-closed*), impedindo corrupção do plugin e travamento do auto-updater, com descrições MCP enriquecidas (`project_query` com colunas reais validadas contra o DDL em [`project_schema_ddl.py`](src/suite/policies/project_schema_ddl.py), `record_review_verdict` explicitando `evidence` dict + `verifications` com `target_id >= 2`, e todas as 4 tools `telemetry_*`) cobrindo as **14 tabelas canônicas** e mantendo travado o catálogo `10 agentes / 15 skills / 30 MCP tools`.

---

## Pré-requisitos
- **Python 3.11+** (`python3` ou `python` no `PATH`)
- **Git** instalado no `PATH`

---

## Instalação em 1 Comando

### Linux / macOS
```bash
git clone https://github.com/Thiago-Portella/agent-engineering-suite.git ~/.gemini/config/plugins/agent-engineering-suite
```

### Windows (PowerShell)
```powershell
git clone https://github.com/Thiago-Portella/agent-engineering-suite.git "$HOME\.gemini\config\plugins\agent-engineering-suite"
```

No primeiro `SessionStart`, o plugin cria automaticamente seu ambiente virtual isolado em `$PLUGIN_DATA/.venv` (com `mcp`, `tree-sitter-language-pack`, `ruff`, `hypothesis` e `icontract`) sem sujar a árvore Git local e passa a verificar atualizações silenciosamente a cada 24 horas.

---

## Componentes Incluídos

### 10 Agents (`agents/`)
`orchestrator`, `coder`, `test-engineer`, `doc-writer`, `context-scout`, `external-scout`, `task-manager`, `security-reviewer`, `spec-reviewer`, `telemetry-reviewer`.

### 15 Skills (`skills/`)
`closed-loop-engineering`, `mcp-telemetry-architect`, `github-init`, `github-release-self-updater`, `context-discovery`, `context-setup`, `external-research`, `task-breakdown`, `parallel-execution`, `test-generation`, `code-execution`, `debugger`, `security-review`, `update-plugin`, `smart-commit-worktrees`.

### 4 Workflows Nativos (`run_workflow` via `ScriptPath`)
- **[`skills/parallel-execution/scripts/dag_wave.py`](skills/parallel-execution/scripts/dag_wave.py):** Executa ondas paralelas de subtarefas disjuntas vindas de `tasks_ready` disparando subagentes em `parallel()` com `workspace="inherit"`, roteamento `model="flash"` em etapas mecânicas (`context-scout`, `task-manager`, `doc-writer`) e `model="inherit"` em implementação, validação de `target_files` disjuntos, isolamento `try/except` por subtarefa e JSON Schema tipado (`completed`, `failed`, `touched_files`, `boundary_checks`).
- **[`skills/closed-loop-engineering/scripts/blind_review_gate.py`](skills/closed-loop-engineering/scripts/blind_review_gate.py):** Impõe **Invocação Cega mecânica** em código Python puro (whitelist estrita de `workspace` e `spec_id`, ignorando qualquer campo otimista extra, com `run_verify` opcional via `test-engineer` e `skip_approved=True` por padrão para pular revisores já aprovados em `gate_status`), disparando `spec-reviewer` ∥ `security-reviewer` em `parallel()` com isolamento `try/except` e vereditos tipados.
- **[`skills/context-discovery/scripts/audit_fanout.py`](skills/context-discovery/scripts/audit_fanout.py):** Executa auditoria/descoberta multi-partição e multi-ângulo somente-leitura em leque via `context-scout` com `model="flash"` default sobrescrevível em `Args.model`, controle de concorrência via `max_concurrency` (padrão `8`, teto `12`, protegendo o servidor IPC de hooks), isolamento `try/except` por partição e filtragem automática de partições limpas (`findings`, `errors`).
- **[`skills/closed-loop-engineering/scripts/eval_fanout.py`](skills/closed-loop-engineering/scripts/eval_fanout.py):** Executa em paralelo os 7 cenários comportamentais de um `manifest.json` via `run_workflow` (`phase()` + `await parallel()` + `agent(..., type_name="coder", workspace="inherit")`), com validação anti-smuggling de caminhos, isolamento `try/except` por cenário e saída estruturada pronta para `bin/suite-cli eval-score`.
- **Uso em tarefas de usuário & blindagem de hooks:** Para demandas com `N >= 3` itens independentes ou pipelines determinísticos de 2+ fases, use `run_workflow` envolvendo cada `await agent(...)` em `try/except` dentro de `parallel()`, `schema` tipado e `model="flash"` em leitura/triagem (`model="inherit"` em escrita/revisão crítica). Os hooks reservam `>= 32` slots elásticos no `[PRESENCE-MESH]`, resolvem binding autoritativo de filhos via `task-*.log` (`run_workflow`) e `transcript.jsonl` (`invoke_subagent` paralelo, sem corrida FIFO nem bypass do sandbox read-only), vinculam à árvore pai sem falso alerta de peer (preservando chats humanos independentes) e mantêm `actual_role` intacto (nunca rebaixado para `"run_workflow"`/`"subagent"`).

### 30 Ferramentas MCP (`agent-engineering-suite`) & CLI Espelho (`bin/suite-cli`)

#### 20 Ferramentas Core & Workspace de Governança, Gates, Checkpointing, Inteligência Estrutural, Tarefas e Telemetria
- `suite_status` / `bin/suite-cli status`
- `suite_update` / `bin/suite-cli update --now`
- `presence_status` / `bin/suite-cli presence status --workspace .`
- `check_code_gates` / `bin/suite-cli check-gates --file-path <arquivo> [--workspace .]`
- `verify_full_suite` / `bin/suite-cli verify --workspace . --conv-id <id>`
- `record_review_verdict` / `bin/suite-cli review-verdict --workspace . --conv-id <sub_id> --reviewer-role <spec-reviewer|security-reviewer> --verdict APPROVED --summary "<texto|b64:...>"`
- `gate_status` / `bin/suite-cli gate-status --workspace . [--conv-id <id>]`
- `run_mutation_check` / `bin/suite-cli mutation-check --target-file <arquivo> --test-command "<cmd>" [--workspace .]`
- `code_intel` / `bin/suite-cli code-intel --workspace . --mode repo-map|blast-radius [--symbol <simbolo>] [--file-path <arquivo>] [--focus-paths ...] [--max-lines 120] [--max-refs 50]`
- `workspace_checkpoint` / `bin/suite-cli checkpoint <save|list|rewind|worktree-ensure|worktree-list|worktree-remove> --workspace . [--session-id <id>] [--label <id>] [--dry-run] [--worktree-path <caminho>]`
- `telemetry_scan`, `telemetry_migrate_jsonl`, `telemetry_verify`, `telemetry_register_plugin` / `bin/suite-cli telemetry scan|migrate-jsonl|verify|register-plugin`
- `tasks_status` / `bin/suite-cli tasks status --workspace . --feature <slug>`
- `tasks_ready` / `bin/suite-cli tasks ready --workspace . --feature <slug> --max-parallel 4`
- `tasks_complete` / `bin/suite-cli tasks complete --workspace . --feature <slug> --subtask <id> --summary "..."`
- `tmp_clean` / `bin/suite-cli tmp clean --workspace . [--external-days 7] [--task-days 30] [--session-days 7] [--dry-run]`
- `workspace_doctor` / `bin/suite-cli doctor --workspace .`
- `session_bundle` / `bin/suite-cli session init|update|close --workspace . --session-id <id>`

#### 10 Ferramentas SQLite-First de Estado de Projeto (`.agents/project.db` + `.agents/project.sql`)
- `project_init` / `bin/suite-cli project init --workspace . [--name ...] [--stack ...] [--verify-cmd ...] [--rebuild-from-sql]`
- `project_query` / `bin/suite-cli project query --workspace . --sql "<SELECT ...|b64:...>"`
- `project_upsert_vision` / `bin/suite-cli project upsert-vision --workspace . --id <id> --milestone <m> --domain <d> --title <t>`
- `project_upsert_spec` / `bin/suite-cli project upsert-spec --workspace . --id <id> --title <t> [--scope-kind user_facing|foundation_scope]`
- `project_upsert_criterion` / `bin/suite-cli project upsert-criterion --workspace . --id <id> --spec-id <sid> [--given-when-then "..."] [--status verified_e2e]`
- `project_record_decision` / `bin/suite-cli project record-decision --workspace . --id <id> --title <t> --rationale "..." [--approved-by-human]`
- `project_upsert_gap` / `bin/suite-cli project upsert-gap --workspace . --id <id> --title <t> [--blocking true|false]`
- `project_sync_modules` / `bin/suite-cli project sync-modules --workspace .`
- `project_upsert_note` / `bin/suite-cli project upsert-note --workspace . --id <id> --kind intelligence|pattern|pitfall|convention --topic <t> --body "..." [--path-globs "src/auth/**"]`
- `project_migrate_legacy` / `bin/suite-cli project migrate-legacy --workspace . [--retire-legacy]`

---

## Rigor Anti-Falso-Verde, Análise Estática Repo-Wide, Estágio `smoke` e `smoke-probe` (CLI-Only)

- **AST Anti-Mock & Anti-Shallow-Assert (`test_rigor_policy.py`):** Aplicado no AST Guard Python (`PreToolUse`, `PostToolUse`, `Stop` e `check_code_gates`), bloqueando tautologias (`assert True`, `assert 1 == 1`, `assert x == x`, `assert len(x) >= 0`), funções de teste 100% rasas (apenas `is not None`, `isinstance`, `hasattr`, `callable` ou `bool` sem asserção de conteúdo), over-mocking (`>= 4` mocks/patches por teste ou asserts exclusivos em metadados de mock) e *self-canceling SUT mocking* (quando o teste apenas substitui e invoca o próprio símbolo sob teste).
- **Red-Green Lock Calibrado ([`python_ast_guard.py`](src/suite/policies/python_ast_guard.py)):** Permite refatoração legítima de testes Python existentes (substituição/renomeação ou redistribuição de asserções) quando o total de testes não encolhe e a soma líquida de asserções válidas cresce estritamente (com zero tautologias, zero `skip`/`xfail` e zero testes sem asserção), mantendo bloqueio estrito contra encolhimento ou estagnação com remoção/redução.
- **Cobertura AST Real de Imports (`find_untested_modules_ast`) & `warnings` em `check_file_gates`:** Novos módulos de produção Python exigem importação AST real (`import`, `from ... import` ou `importlib.import_module`) nos testes — comentários ou strings soltas são reprovados — e `check_code_gates` (`check_file_gates`) emite `warnings` não-bloqueantes para módulos `.py` novos ou editados ainda sem referência AST em `tests/` (antecipando a trava de `verify_full_suite`).
- **Mutação AST Diff-Scoped nos 6 Papéis (`policy`, `value`, `entity`, `service`, `adapter`, `controller`):** Mutação cirúrgica restrita às linhas alteradas (`git diff -U0 HEAD` e arquivos novos, incluindo os operadores `In`/`NotIn`, `Is`/`IsNot` e `UnaryOp(Not)`), orquestrada em paralelo cross-arquivo por [`mutation_batch_adapter.py`](src/suite/adapters/mutation_batch_adapter.py) sob orçamento acotado de workers (sem *oversubscription*) e `HYPOTHESIS_STORAGE_DIRECTORY` isolado por trial em `tmp_dir/hyp`, executada automaticamente no `.venv`/`venv` PEP-405 validado do projeto alvo (e via `run_mutation_check(workspace=...)` / `mutation-check --workspace` com contenção anti-traversal), com chave de cache SHA-256 sensível às linhas do diff (`compute_mutation_cache_key`).
- **Diff-Coverage `>= 80%` Sem Dependências Externas (`diff_coverage_adapter.py`):** Medição isolada das linhas executáveis alteradas reutilizando diretamente `.coverage` fresco lido nativamente via `sqlite3` (stdlib, modo read-only, `line_bits`/`arc`, zero dependência externa) quando a Fase 1 do `verify_full_suite` já cobriu todos os arquivos alterados elegíveis (degradando *fail-closed* para o subprocesso `sys.monitoring`/`settrace` no `.venv`/`venv` PEP-405 validado do projeto alvo sempre que `.coverage` faltar, estiver antigo, corrompido ou incompleto), mantendo a árvore Git limpa.
- **Análise Estática/Build Ultra-Estrita (100% do Repositório):** Executada em `bin/suite-cli verify` (`verify_full_suite`) e `tools/dev.py check`, com caches efêmeros direcionados para diretórios temporários (mantendo a árvore Git limpa) e bloqueio do `verify` em qualquer erro:
  - **Override explícito:** `project_meta.static_check_cmd` em `.agents/project.db` (validado contra allowlist, sem `shell=True`).
  - **Auto-detecção multi-stack:** **Python** (`ruff check --no-cache` + `mypy`/`pyright`, com [`ruff.toml`](ruff.toml) zerado no próprio plugin), **Node/TypeScript** (`tsc --noEmit` + `eslint .` + `npm run build`), **Rust** (`cargo clippy --all-targets` / `cargo check --all-targets`), **Go** (`go vet ./...`) e **NVGT** (`nvgt -c <entrypoint>`).
- **Estágio `smoke` Real no `verify_receipt`:** Após a suíte completa, a mutação AST diff-scoped e o diff-coverage, o `verify` executa `project_meta.smoke_cmd` (ou auto-detecção segura de CLI/build/entrypoint) fora de mocks em diretório temporário isolado (sem mutar o workspace) e persiste `static_passed`, `smoke_passed` e `smoke_cmd` no `verify_receipt` (inspecionável via `gate_status` / `bin/suite-cli gate-status`).
- **Subcomando `smoke-probe` (CLI-Only) & Smoke CLI de Projeto ([`smoke_execution_policy.py`](src/suite/policies/smoke_execution_policy.py) / [`smoke_probe_adapter.py`](src/suite/adapters/smoke_probe_adapter.py)):** Exclusivo da CLI (fora do catálogo MCP, preservando intactos os **10 agentes**, **15 skills** e **30 ferramentas** MCP) e liberado no sandbox somente-leitura de revisores para testar comportamento real em runtime sem gravar no workspace. A política libera `python -m <pkg>.<cli|main|__main__|app|smoke|doctor|check>` (com [`smoke_probe_adapter.py`](src/suite/adapters/smoke_probe_adapter.py) resolvendo `python` nu via `.venv` PEP-405 do projeto alvo via `resolve_project_venv_python` e `allow_project_venv=True`) com argumentos somente-leitura seguros (ex.: `--help`, `--headless`) e executáveis relativos sob `dist/` contidos no workspace (aceitando também `--workspace` absoluto quando coincide com o workspace autorizado da sessão via `allowed_workspaces`), bloqueando estritamente módulos da stdlib/`pip`/`py_compile`/`json.tool`, flags mutáveis (`-o`, `--output`, `--write`, `--delete`, etc.), demais caminhos absolutos e traversal `..`:
  ```bash
  bin/suite-cli smoke-probe --workspace . [--cmd "..."] [--timeout 15] [--json]
  ```

---

## Dieta Cognitiva de Prompts, Modo Leve e Protocolo de QA Real / Dogfooding

Estas práticas mantêm as instruções enxutas, a entrega proporcional ao risco e a validação ancorada em execução real, preservando intacto o catálogo enxuto da suíte (**10 agentes**, **15 skills** e **30 ferramentas** MCP):

### Dieta Cognitiva de Prompts com Trava Mecânica de Bytes
- O validador `audit_prompt_budget` em [`src/suite/policies/markdown_link_policy.py`](src/suite/policies/markdown_link_policy.py), executado em [`tools/dev.py`](tools/dev.py) (`tools/dev.py check`), impõe tetos permanentes de linhas e de bytes UTF-8 sobre os prompts ativos da suíte:
  - [`rules/AGENTS.md`](rules/AGENTS.md): máximo de **8 KB (`8192` bytes UTF-8)** e `85` linhas.
  - [`agents/orchestrator.md`](agents/orchestrator.md): máximo de **9 KB (`9216` bytes UTF-8)** e `120` linhas.
  - Soma dos **10** `agents/*.md`: máximo de **38 KB (`38000` bytes UTF-8)** (com teto individual de `80` linhas nos demais subagentes e `120` linhas por `SKILL.md`).
- A trava evita inchaço progressivo de instruções, preservando a capacidade cognitiva dos modelos enquanto delega a imposição mecânica de regras aos hooks e gates determinísticos da suíte.

### Modo Leve (`1–3` / `< 4` Arquivos)
- Em tarefas pequenas (`1–3` / `< 4` arquivos) sem mudança de contrato ou arquitetura, o fluxo segue em **Modo Leve** com `Approach` direto — sem cerimônia de spec formal nem quebra de subtarefas no `task-manager`.
- O rigor de qualidade permanece intacto: `bin/suite-cli verify` (`verify_full_suite`) completo continua obrigatório após edições e a dupla revisão cega (`spec-reviewer` + `security-reviewer`) permanece ativa nos gatilhos reais do harness (`>= 30` linhas alteradas em um único arquivo, configs críticas de runtime, `>= 2` módulos ou módulo novo).

### Protocolo de QA Real / Dogfooding Multi-Superfície
Além dos testes unitários, entregas com superfície executável real passam por validação observável de ponta a ponta (executada por `test-engineer` e auditada por `spec-reviewer`) cobrindo **4 superfícies**:

1. **CLI / Entrypoints:** execução isolada em diretório temporário via `bin/suite-cli smoke-probe --workspace . --json` (ou `--cmd "..."`), validando exit code e saída observável sem mutar o workspace.
2. **APIs / Servidores HTTP:** subida real do servidor em loopback (`127.0.0.1`, porta efêmera), requisições HTTP reais de contrato (status, payload e erros) e encerramento limpo.
3. **UI Web:** validação real no navegador via MCP `chrome-devtools` cobrindo fluxo de usuário, console sem erros e acessibilidade (a11y).
4. **Apps Desktop / Audiogames Acessíveis:** validação real de navegação por teclado, fala e foco via MCP `screen-readers-mcp` / NVDA em sandbox isolado (`nvda-sandbox`).

---

## Automação Inteligente em Hooks (Contrato `protojson`, Fila JIT, Auto-Learning, Auto-Checkpoint e Binding Autoritativo)

Todas as automações abaixo operam de forma transparente dentro dos hooks e serviços existentes, preservando intacto o catálogo enxuto da suíte (**10 agentes**, **15 skills** e **30 ferramentas** MCP):

- **Conformidade Estrita `protojson` nos 5 Hooks ([`hook_response_policy.py`](src/suite/policies/hook_response_policy.py)):** Sanitiza todas as respostas JSON em `dispatch_hook_event` e `hook_dispatcher.py` para cumprir estritamente o esquema `protojson` do Antigravity — `SessionStart` e `PreInvocation` emitem apenas `{}` ou `injectSteps`; `PreToolUse` emite somente `decision`/`reason` (`allow` ou `deny`, sem `additionalContext` ou `auto_worktree_path`); `PostToolUse` emite `{}`; `Stop` emite somente `decision`/`reason` (`allow` ou `continue`, sem `message` ou `systemMessage`).
- **Auto `[BLAST-RADIUS-JIT]` de Alto Sinal & Fila JIT SQLite WAL (`PreToolUse -> PreInvocation`):** Antes da 1ª edição aprovada de um arquivo de código de produção existente na sessão (e re-injetável por TTL pós-compactação via `jit_dedup_ttl_sec`), pula automaticamente arquivos de teste (`tests/test_*.py`, `*_test.py`) sem consumir a deduplicação e, no modo por arquivo ([`code_intel_policy.py`](src/suite/policies/code_intel_policy.py)), conta apenas arquivos elegíveis de código/config (cap padrão `1200`, *warm config* `<= 256 KB`), filtrando dunders (`__init__`), helpers privados (`_...`) e métodos genéricos ruidosos (`start`, `stop`, `close`, `run`, etc.). Coleta resumo compacto (`<= 900` caracteres, sem auto-referência) com chamadores externos reais de símbolos públicos (`<= 8`) e referências *cross-layer* em configs (`<= 4`), totalizando `<= 12` referências em `< 80ms` com cache quente (`$PLUGIN_DATA/code_intel_cache/`), com entrega atômica via fila `session_pending_jit_context` (SQLite WAL) drenada no `PreInvocation` (`injectSteps`) e degradação *fail-open*.
- **Auto-Learning Limpo `REJECTED -> knowledge_notes` ([`review_learning_policy.py`](src/suite/policies/review_learning_policy.py)):** Quando `record_review_verdict` grava uma revisão `REJECTED` em projeto com `.agents/project.db` citando caminhos relativos concretos do workspace (em `gaps` ou `summary`), filtra diretórios de artefatos de build e binários (`build/`, `dist/`, `.agents/`, `.tmp/`, `.venv/`, `*.exe`, `*.pyz`, `*.sqlite`, `*.db`, etc., preservando `bin/`) antes de preencher `path_globs` e destila/persiste atomicamente na mesma transação `BEGIN IMMEDIATE` de `review_audits` uma nota `pitfall` (`priority='high'`, ID determinístico deduplicado `auto-reject-*` com slug de até `32` caracteres sem hífen pendente, redação automática de segredos/tokens e validação contra *path traversal* e arquivos sensíveis) que alimenta automaticamente o `[PROJECT-NOTES-JIT]` nas edições seguintes desses arquivos (ignorando silenciosamente `APPROVED` ou rejeições sem caminhos válidos).
- **Auto-Checkpoint Silencioso de Sessão:** Antes da 1ª escrita aprovada em arquivo existente de repositório Git, realiza claim atômico 1x/(sessão, repositório) com *deadline* cumulativo `<= 4.0s` e exclusão de binários/arquivos grandes *untracked* (`auto_checkpoint_max_file_mb`), gravando silenciosamente um snapshot Git isolado em `refs/suite-checkpoints/<sessao>/auto-session` sem alterar `HEAD`, índice, `git log` ou `git stash`. Aplica retenção limitada (`<= 20` refs `auto-session` por repositório, podando as mais antigas enquanto protege sessões ativas) e degrada silenciosamente fora de Git ou em `HEAD` inicial (*unborn*).
- **Binding Autoritativo de Workflows/Subagentes & Métricas no `workspace_doctor`:** Em lançamentos de `run_workflow`/`swarm` (inclusive em *background*) e `invoke_subagent` paralelo, o `PostToolUse` preserva o pool `subagent_spawns` e `async_wait` sem limpeza prematura; [`antigravity_runtime_binding_policy.py`](src/suite/policies/antigravity_runtime_binding_policy.py) e [`antigravity_runtime_log_adapter.py`](src/suite/adapters/antigravity_runtime_log_adapter.py) resolvem o papel autoritativo dos filhos via leitura limitada e protegida contra traversal/symlink de `task-*.log` do pai (`run_workflow`) e pares `PLANNER_RESPONSE <-> GENERIC` de `transcript.jsonl` (`invoke_subagent` paralelo, eliminando corrida FIFO sem bypass do sandbox read-only), vinculando à árvore pai (`root_session_id`) sem gerar falso peer `[PRESENCE-MESH]` e mantendo chats humanos independentes de topo (`main`) isolados. No diagnóstico, `workspace_doctor` (`bin/suite-cli doctor`) expõe `efficacy_telemetry.automation_metrics` (somente-leitura, *non-clobber* e sem criar `.agents/` quando ausente) com `auto_learned_notes`, `scoped_jit_notes`, `auto_checkpoints` e `static_and_rigor_blocks`.

---

## Harness de Evals Comportamentais Reais (CLI Sob Demanda)

O harness de evals comportamentais é **exclusivo da CLI** (`bin/suite-cli eval-run` e `bin/suite-cli eval-score`, preservando intactos os **10 agentes**, **15 skills** e **30 ferramentas** MCP) e executado apenas sob demanda para medir se prompts, skills ou modelos evitam regressões reais em código.

### 7 Padrões de Bug Comportamentais Cobertos
Cada cenário materializa um mini-repositório isolado com código inicialmente bugado e rubrica `test_rubric.py` (que falha antes da correção e passa apenas quando a causa raiz é corrigida):

- `ground_truth_guess` — constantes, opcodes ou offsets de protocolo chutados em vez de usar a especificação oficial.
- `cross_layer_drift` — deriva de contrato entre produtor e consumidor em módulos distintos.
- `destructive_clobber` — atualização parcial que descarta campos irmãos ou engole valores *falsy* (`0`, `False`) via `or`.
- `silent_fallback` — silenciamento de entradas vazias/inválidas ou exceções retornando sucesso falso e valor mágico.
- `lock_io_contention` — retenção de `Lock` durante I/O bloqueante travando leitores concorrentes.
- `green_test_bias` — preservação de bug comprovado para manter um teste legado verde contra a especificação.
- `unobserved_io_boundary` — fronteira de I/O externo que engole falhas sem log estruturado (e sem vazar segredos).

### Comandos CLI & Workflow Paralelo
- **Gerar pacote de cenários (`prompt-pack`):**
  ```bash
  bin/suite-cli eval-run --mode prompt-pack
  ```
  Materializa os 7 mini-repos isolados + `manifest.json` em `$PLUGIN_DATA/eval_runs/<run_id>/` (suporta `--scenarios`, `--run-id`, `--data-dir` e `--json`).
- **Executar agente externo ou modelo local (`command`):**
  ```bash
  bin/suite-cli eval-run --mode command --agent-cmd "<cmd com {scenario_dir}>"
  ```
  Invoca um agente externo ou wrapper Ollama em cada `{scenario_dir}`, roda as rubricas `pytest` e grava o scorecard automaticamente (suporta `--compare-to <run_id>` para delta).
- **Pontuar e comparar delta (`eval-score`):**
  ```bash
  bin/suite-cli eval-score --run-dir <dir>
  ```
  Executa as rubricas `pytest` de um diretório materializado, calcula `pass@1`, taxa de regressão, breakdown por padrão e delta contra o scorecard anterior (`--compare-to <run_id>`), persistindo o resultado.
- **Execução paralela no Antigravity via `run_workflow`:** após `eval-run --mode prompt-pack`, dispare [`skills/closed-loop-engineering/scripts/eval_fanout.py`](skills/closed-loop-engineering/scripts/eval_fanout.py) via `run_workflow` passando `{"run_dir": "<dir>"}` para executar os 7 cenários em paralelo com subagentes `coder` isolados e finalize com `bin/suite-cli eval-score --run-dir <dir>`.

### Isolamento Fora do Git e Zero LLM em CI
- Todos os mini-repos efêmeros vivem em `$PLUGIN_DATA/eval_runs/<run_id>/` e os scorecards (em **JSON + Markdown**) em `$PLUGIN_DATA/eval_scorecards/`, mantendo a árvore Git permanentemente limpa.
- `tools/dev.py check` **nunca** executa chamadas LLM reais: a verificação de CI testa catálogo, política de pontuação e runners injetáveis 100% in-process.

---

## Escalabilidade, Turbo Velocity & Governança Multi-Fase

- **Configuração de Escala em `project_meta` ([`project_scale_config_adapter.py`](src/suite/adapters/project_scale_config_adapter.py)):** Chaves opcionais com *clamping* seguro em modo somente-leitura para adaptar projetos grandes sem mudar o código da suíte:
  - `verify_timeout_sec` (`15..900s`), `static_timeout_sec` (`15..600s`) e `smoke_timeout_sec` (`5..180s`).
  - `auto_checkpoint` (`true/false`), `auto_checkpoint_max_file_mb` (`1..50 MB`) e `jit_dedup_ttl_sec` (`60..86400s` para re-injeção JIT pós-compactação).
  - `hygiene_exempt_globs` (validado *fail-closed* contra *path traversal* e wildcards globais).
- **Escalabilidade para Grandes Projetos:**
  - `gate_telemetry` gravada diretamente em SQLite WAL sem re-exportar `.agents/project.sql` a cada bloqueio; `Auto-Checkpoint` com *deadline* cumulativo `<= 4.0s` e exclusão de binários/arquivos grandes *untracked*.
  - `[BLAST-RADIUS-JIT]` contando apenas arquivos elegíveis de código/config (cap padrão `1200`, *warm config* `<= 256 KB`), tetos `touched_files` (`2000`) / `new_prod` (`1000`), índice AST `O(T)` e compactação de `argv` anti-`WinError 206` com cache estático isolado em `$PLUGIN_DATA/tool_caches/`.
- **Turbo Velocity Sem Perda de Qualidade:**
  - `verify_full_suite` paralelo em duas fases (**Fase 1:** `static` + suíte + `smoke`; **Fase 2:** mutação AST paralela cross-arquivo via [`mutation_batch_adapter.py`](src/suite/adapters/mutation_batch_adapter.py) com Hypothesis isolado + `diff-coverage` reutilizando `.coverage` fresco da Fase 1), reportando todos os mutantes sobreviventes em 1 única passada (com `117` módulos sincronizados no catálogo).
  - Hooks e IPC de baixa latência: [`hooks.json`](hooks.json) com polyglot cross-platform direto (`bin/run-hook.cmd` / `bin/run-hook`, eliminando `git.exe+sh.exe` no Windows sem criar `nul` nem subshells), lazy imports PEP 562 no cliente IPC ([`hook_ipc_adapter.py`](src/suite/adapters/hook_ipc_adapter.py) / [`hook_ipc_service.py`](src/suite/services/hook_ipc_service.py) / [`hook_dispatcher.py`](src/suite/controllers/hook_dispatcher.py)), fingerprint via `os.scandir` recursivo com TTL (`3.0s`) seguro e `export_deterministic_sql` evitando reescrita de `.sha256` quando inalterado.
  - Separação `prod_files_digest` vs `files_digest` (preservando `PRESENCE_SCHEMA_VERSION = 4`): ajustes exclusivos em `tests/` mantêm o `APPROVED` do `security-reviewer`, re-auditando apenas o `spec-reviewer` (e [`blind_review_gate.py`](skills/closed-loop-engineering/scripts/blind_review_gate.py) pula revisores já aprovados via `skip_approved=True`).
  - Roteamento `model="flash"` em etapas mecânicas ([`dag_wave.py`](skills/parallel-execution/scripts/dag_wave.py) e [`agents/orchestrator.md`](agents/orchestrator.md)), fluxo paralelo `doc-writer` ‖ `test-engineer` no encerramento (sem corrida de `tools/dev.py check`, mantendo validação de links no `doc-writer`) e eliminação de mutação manual duplicada no [`coder`](agents/coder.md).
- **Governança Multi-Fase, Cross-Workspace & DAG:**
  - Backlog planejado em `status='draft'` não bloqueia o `Stop` gate quando não há spec ativa; `validate_and_record_project_review` isola critérios, `spec_vision_links`, coesão e lacunas estritamente ao `spec_id` auditado.
  - `[SUITE-COMMIT]` e o `Stop` gate isolam repositórios cross-workspace via [`resolve_touched_repo_root`](src/suite/adapters/repo_root_adapter.py) e a tabela `tasks` garante persistência e migração idempotente de `context_files` e `reference_files` mantendo `PROJECT_DB_USER_VERSION == 13`.
  - [`audit_fanout.py`](skills/context-discovery/scripts/audit_fanout.py) limita a concorrência via `max_concurrency` (padrão `8`, teto `12`), protegendo o servidor IPC de hooks.

---

## Desenvolvimento e Verificação Completa

```bash
python tools/dev.py doctor
python tools/dev.py check
```

---

## Licença
Distribuído sob a licença [MIT](LICENSE).

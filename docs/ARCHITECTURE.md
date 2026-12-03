# Arquitetura do Sistema — `agent-engineering-suite`

## 1. Visão Geral e Fluxo de Dependências

```mermaid
flowchart TD
    B["Launchers Multiplataforma (bin/)"] --> C["Controllers (src/suite/controllers/)"]
    C --> S["Services (src/suite/services/)"]
    S --> P["Policies Puras (src/suite/policies/)"]
    S --> A["Adapters de I/O e PLUGIN_DATA (src/suite/adapters/)"]
```

### Descrição Textual da Arquitetura (Acessível para Leitor de Tela / NVDA)
1. **Camada de Disparo Multiplataforma (`bin/`):** Scripts finos compatíveis com Windows (`cmd /c`) e Unix (`sh -c`) resolvem o interpretador Python preferencial em `$PLUGIN_DATA/.venv` (ou caem para o Python do sistema enquanto o ambiente virtual inicial é construído em segundo plano) e executam um único processo por evento.
2. **Camada de Entrada (`src/suite/controllers/`):** Três pontos de entrada finos — `hook_dispatcher.py` para eventos de ciclo de vida do `hooks.json`, `suite_cli.py` para chamadas de linha de comando e subagentes sem MCP, e `mcp_server.py` para ferramentas MCP tipadas via `stdio`. Nenhum controlador contém regra de domínio.
3. **Camada de Aplicação (`src/suite/services/`):** Orquestra os fluxos completos de ciclo de vida (`lifecycle_service.py`), automação de sessões e allowlist do `orchestrator` (`session_lifecycle_service.py`), coordenação multi-agente (`presence_service.py`), travas estáticas e de verificação final (`verification_service.py`), certificação de suíte e vereditos (`review_certification_service.py`), gerenciamento de `.venv` e auto-update (`runtime_env_service.py`), tarefas paralelas `.tmp/` e auditoria de links Markdown (`task_workspace_service.py`), diagnóstico de workspace e trilha auditável de sessões (`workspace_doctor_service.py`), além da arquitetura de telemetria (`telemetry_service.py`).
4. **Núcleo de Políticas Puras (`src/suite/policies/`):** Módulos 100% determinísticos e livres de I/O (proibidos de importar `os`, `sys`, `pathlib`, `subprocess` ou `sqlite3`), cobrindo Gate U7, AST Python, AST poliglota, detecção de comandos de teste por linguagem, geração de mutantes AST, orçamento de velocidade de testes, gates de revisão, allowlist MCP do `orchestrator` e guardrail MVI, grafo DAG e esquema v2 de tarefas paralelas, avaliação de roteamento, validação de links Markdown/orçamento de prompts, validação MVI e sincronia de catálogo, trilha auditável de sessões `.tmp/sessions/`, catálogo de 18 ferramentas MCP, perfis de telemetria e agendamento de 24h.
5. **Camada de Adaptadores (`src/suite/adapters/`):** Isola toda leitura, escrita e subprocessos silenciosos (`CREATE_NO_WINDOW` + `SW_HIDE`, zero janela visível) no sistema operacional, mantendo 100% dos dados mutáveis (`presence_mesh.db` com tabelas de presença, verificação, vereditos de revisão e flags de runtime de sessão, `updater_state.json`, `logs/updater.log` e `.venv`) dentro de `$PLUGIN_DATA`, preservando a árvore Git do plugin limpa para `git pull --ff-only`, isolando o I/O seguro de `.tmp/` (anti-path-traversal), sessões em `.tmp/sessions/` e coleta de arquivos MVI/Markdown no workspace.

---

## 2. Onde vive (Mapa Canônico de Módulos)

| Subsistema / Preocupação | Caminho no Repositório | Papel (`Role`) | Invariante Principal |
| :--- | :--- | :--- | :--- |
| Pacote raiz da suíte | `src/suite/__init__.py` | `value` | Versão semântica e metadados imutáveis do pacote |
| Pacote de políticas | `src/suite/policies/__init__.py` | `value` | Namespace das políticas puras |
| Identidade pura de caminhos | `src/suite/policies/path_identity_policy.py` | `policy` | Zero I/O; normalização POSIX determinística e detecção de artefatos |
| Higiene de código Gate U7 | `src/suite/policies/code_hygiene_policy.py` | `policy` | Zero I/O; exige `Role:`, `<= 250` linhas e bloqueia `utils`/`helpers` |
| Guardião AST Python | `src/suite/policies/python_ast_guard.py` | `policy` | Zero I/O; Red-Green Lock, anti-`skip`, anti-`except` mudo e pureza de `Role:` |
| Guardião AST Multi-Linguagem | `src/suite/policies/polyglot_ast_guard.py` | `policy` | Zero I/O; bloqueia `skip`, `catch` vazio e I/O em `policy`/`value` em TS/JS, Rust, Go e C# |
| Política Multi-Stack de Testes | `src/suite/policies/stack_command_policy.py` | `policy` | Zero I/O; valida suítes completas sem filtros parciais em 6 stacks |
| Política de Mutação AST | `src/suite/policies/mutation_policy.py` | `policy` | Zero I/O; injeta 1 mutante cirúrgico por vez e audita rigor da suíte |
| Política de Velocidade de Testes | `src/suite/policies/test_speed_policy.py` | `policy` | Zero I/O; detecta anti-padrões lentos via AST e aplica orçamento de latência |
| Política de Gates e Revisão de Agentes | `src/suite/policies/agent_gate_policy.py` | `policy` | Zero I/O; impacto escalonado, sandbox read-only de revisores e anti-spoofing |
| Política de Guarda do Orchestrator e MVI | `src/suite/policies/orchestrator_guard_policy.py` | `policy` | Allowlist física MCP (17/18 tools da suíte), detecção segura de perfil `orchestrator` e condição pura do guardrail MVI no `Stop` Gate |
| Política de Grafo de Tarefas Paralelas | `src/suite/policies/task_graph_policy.py` | `policy` | Zero I/O; validação DAG `depends_on`, detecção de ciclos, seleção `ready` disjunta e plano `.tmp/` |
| Política de Esquema de Tarefas v2 | `src/suite/policies/task_schema_policy.py` | `policy` | Validação pura Schema v2 de subtarefas (`suggested_agent`, `agent_id` e objetos `{path, lines, reason}`) |
| Política de Avaliação de Roteamento | `src/suite/policies/routing_eval_policy.py` | `policy` | Avaliador determinístico puro de conformidade de timeline de roteamento de subagentes |
| Política de Links Markdown e Orçamento | `src/suite/policies/markdown_link_policy.py` | `policy` | Zero I/O; extração pura de links relativos Markdown, resolução POSIX e orçamento de prompts |
| Política de Contexto MVI e Catálogo | `src/suite/policies/context_mvi_policy.py` | `policy` | Zero I/O; valida `< 200` linhas, cabeçalhos padronizados, links MVI, `Codebase References`, sincronia de catálogo e hint de 1 linha |
| Política de Trilha de Sessões | `src/suite/policies/session_bundle_policy.py` | `policy` | Zero I/O; valida `session_id` anti-path-traversal, máquina de estados de `.manifest.json` e plano de retenção de `.tmp/sessions/` |
| Catálogo Declarativo de Ferramentas MCP | `src/suite/policies/mcp_tools_catalog.py` | `value` | Esquemas JSON imutáveis das 18 ferramentas do servidor MCP |
| Perfis Universais de Telemetria | `src/suite/policies/telemetry_profile_policy.py` | `policy` | Zero I/O; classifica projetos em 5 perfis generalistas e define tabelas canônicas |
| Agendamento de Auto-Update e Hash | `src/suite/policies/update_schedule_policy.py` | `policy` | Zero I/O; janela estrita de 86.400s e digest SHA-256 de requisitos |
| Pacote de adaptadores | `src/suite/adapters/__init__.py` | `value` | Namespace dos adaptadores de infraestrutura |
| Resolução de `PLUGIN_DATA` | `src/suite/adapters/plugin_data_paths.py` | `adapter` | Garante zero escrita de runtime dentro de `PLUGIN_ROOT` |
| Subprocessos Silenciosos Multiplataforma | `src/suite/adapters/silent_subprocess_adapter.py` | `adapter` | Aplica `CREATE_NO_WINDOW` + `SW_HIDE`, zero `DETACHED_PROCESS` e filtra `WindowsApps` |
| Descoberta de Repositório e Stack | `src/suite/adapters/repo_root_adapter.py` | `adapter` | Resolve `.git`, worktrees e manifestos de linguagem no disco |
| Bootstrap e Auto-Reparo de `.venv` | `src/suite/adapters/venv_bootstrap_adapter.py` | `adapter` | Provisiona e repara (`ensurepip`) `$PLUGIN_DATA/.venv` com lock sem abrir janela |
| Auto-Updater Silencioso Git | `src/suite/adapters/git_auto_updater_adapter.py` | `adapter` | Executa `git pull --ff-only` apenas em árvore limpa e registra log em `PLUGIN_DATA` |
| Armazenamento SQLite de Presença | `src/suite/adapters/presence_store_adapter.py` | `adapter` | SQLite WAL com `PRAGMA foreign_keys=ON` e papéis de subagentes em `$PLUGIN_DATA/presence_mesh.db` |
| Consultas de Grafo de Presença | `src/suite/adapters/presence_graph_adapter.py` | `adapter` | Agrupa sessões por árvore de topo e rastreia alinhamento de arquivos |
| Armazenamento SQLite de Verificação | `src/suite/adapters/verification_store_adapter.py` | `adapter` | Persiste `dirty_code`, snapshots SHA-256 e selos `review_verdicts` por `root_session_id` |
| Execução de Verificação e Mutação | `src/suite/adapters/verification_state_adapter.py` | `adapter` | Executa `verify_full_suite` na raiz do repo, `git status` e mutação AST segura |
| Adaptador Opcional Tree-Sitter | `src/suite/adapters/tree_sitter_adapter.py` | `adapter` | Extrai nós sintáticos reais quando `tree-sitter-language-pack` está presente |
| Adaptador SQLite de Telemetria | `src/suite/adapters/telemetry_sqlite_adapter.py` | `adapter` | Inspeciona projetos, migra `.jsonl` e valida servidores MCP |
| Adaptador de Workspace `.tmp/` e Markdown | `src/suite/adapters/tmp_workspace_adapter.py` | `adapter` | I/O seguro de `.tmp/tasks/` anti-path-traversal, limpeza com `dry_run` e coleta de Markdown |
| Adaptador de Sessões e Diagnóstico | `src/suite/adapters/workspace_session_adapter.py` | `adapter` | I/O atômico em `.tmp/sessions/{id}/.manifest.json` anti-path-traversal, leitura MVI/catálogo e checagem de `.venv`/`presence_mesh.db` |
| Adaptador de Estado de Runtime de Sessão | `src/suite/adapters/session_runtime_state_adapter.py` | `adapter` | Persistência SQLite WAL de flags de runtime (`session_runtime_flags`) e detecção segura de workspace de projeto real/Git |
| Pacote de serviços | `src/suite/services/__init__.py` | `value` | Namespace dos serviços de aplicação |
| Serviço de Coordenação de Presença | `src/suite/services/presence_service.py` | `service` | Governa alertas de pares, handshakes e prevenção de colisão |
| Serviço de Verificação Zero-Bug | `src/suite/services/verification_service.py` | `service` | Aplica gates no `PreToolUse`, `PostToolUse` e `Stop` escalonado |
| Serviço de Certificação e Vereditos | `src/suite/services/review_certification_service.py` | `service` | Executa `verify_full_suite`, `record_review_verdict`, `gate_status` e mutação AST |
| Serviço de Ambiente e Auto-Update | `src/suite/services/runtime_env_service.py` | `service` | Coordena `suite_status`, bootstrap de `.venv` e disparo 24h do updater |
| Serviço Unificado de Ciclo de Vida | `src/suite/services/lifecycle_service.py` | `service` | Combina presença, gates, runtime e hint de 1 linha do `SessionStart` em 1 chamada por evento de hook |
| Serviço de Telemetria MCP | `src/suite/services/telemetry_service.py` | `service` | Orquestra `scan`, `migrate-jsonl`, `verify` e `register-plugin` |
| Serviço de Tarefas Paralelas e `.tmp/` | `src/suite/services/task_workspace_service.py` | `service` | Orquestra `tasks_status`, `tasks_ready`, `tasks_complete`, `tmp_clean` e `audit_markdown_links` |
| Serviço de Diagnóstico e Sessões | `src/suite/services/workspace_doctor_service.py` | `service` | Orquestra `workspace_doctor`, `session_bundle` (`init`/`update`/`close`), retenção de `.tmp/sessions/` e hint de `SessionStart` |
| Serviço de Ciclo de Vida de Sessões | `src/suite/services/session_lifecycle_service.py` | `service` | Ciclo *lazy* automático de `.tmp/sessions/`, aplicação da allowlist MCP do `orchestrator` e guardrail MVI (1 vez) no `Stop` Gate |
| Pacote de controladores | `src/suite/controllers/__init__.py` | `value` | Namespace dos controladores de entrada |
| Despachante Único de Hooks | `src/suite/controllers/hook_dispatcher.py` | `controller` | Traduz JSON `stdin`/`stdout` para `lifecycle_service` |
| CLI Espelho Multiplataforma | `src/suite/controllers/suite_cli.py` | `controller` | Interface de linha de comando para subagentes e automação (18 ferramentas espelhadas) |
| Servidor MCP Nativo da Suíte | `src/suite/controllers/mcp_server.py` | `controller` | Servidor MCP `stdio` resiliente com 18 ferramentas tipadas |
| Instrumento de Voo Único | `tools/dev.py` | `controller` | Executa `doctor` e `check` validando `Role:`, 250 linhas, arquitetura, sincronia de manual, links Markdown e `pytest` |

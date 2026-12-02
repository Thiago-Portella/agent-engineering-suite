# Behaviour Spec 0007: Execução Paralela, Gestão `.tmp/`, Documentação Viva, Links Markdown e Evals Comportamentais

## Exemplos Concretos de Uso (Aprovados pelo Humano)

```bash
# 1) Gestão determinística de grafo de subtarefas em .tmp/tasks/<feature>/ (CLI espelho):
bin/suite-cli tasks status --workspace . --feature parallel-rollout
bin/suite-cli tasks ready --workspace . --feature parallel-rollout --max-parallel 4
bin/suite-cli tasks complete --workspace . --feature parallel-rollout --subtask 02 --summary "Implementado com testes"

# 2) Limpeza segura de artefatos efêmeros em .tmp/ (dry-run e execução real):
bin/suite-cli tmp clean --workspace . --external-days 7 --task-days 30 --dry-run
bin/suite-cli tmp clean --workspace . --external-days 7 --task-days 30

# 3) Validação completa incluindo links Markdown e evals contratuais in-process:
python tools/dev.py check
```

```json
// 4) Chamadas equivalentes via servidor MCP nativo (16 ferramentas):
// tasks_status({"workspace": ".", "feature": "parallel-rollout"})
// tasks_ready({"workspace": ".", "feature": "parallel-rollout", "max_parallel": 4})
// tasks_complete({"workspace": ".", "feature": "parallel-rollout", "subtask_id": "02", "summary": "Implementado com testes"})
// tmp_clean({"workspace": ".", "external_days": 7, "task_days": 30, "dry_run": true})
```

## Cenários Observáveis (Mapeados 1-para-1 em Testes Automatizados)

### Cenário 1: Validação de DAG, Detecção de Ciclos e Seleção de Lote `ready` com Disjunção Estrita de Arquivos
- **Dado (Given):** Uma feature em `.tmp/tasks/<feature>/` com `task.json` e múltiplos `subtask_NN.json` declarando `depends_on`, `status` e alvos de arquivo (`deliverables`, `files` ou `target_files`).
- **Quando (When):** `tasks_ready` (ou `suite-cli tasks ready`) calcula a próxima onda paralela com `max_parallel`.
- **Então (Then):**
  - Apenas subtarefas pendentes cujas dependências em `depends_on` já estão concluídas são elegíveis;
  - Se duas subtarefas elegíveis compartilharem qualquer caminho de arquivo normalizado em `deliverables`/`files`/`target_files`, apenas a primeira na ordem determinística entra no lote, prevenindo colisões de escrita paralela;
  - Se houver ciclo no DAG ou dependência inexistente, o serviço reporta erro estruturado explícito sem retornar lote inválido.

### Cenário 2: Progresso (`tasks_status`) e Conclusão Segura (`tasks_complete`) com Proteção Anti-Path-Traversal
- **Dado (Given):** Uma feature válida em `.tmp/tasks/<feature>/` ou tentativa maliciosa de `feature` / `subtask_id` contendo `..`, barras de caminho ou prefixos fora de `.tmp/tasks/`.
- **Quando (When):** O chamador executa `tasks_status` ou `tasks_complete`.
- **Então (Then):**
  - Para entradas válidas, `tasks_status` retorna contagem exata (`total`, `completed`, `in_progress`, `pending`, `blocked` e percentual) e `tasks_complete` atualiza atomicamente o `subtask_NN.json` alvo (status concluído + carimbo/nota) refletindo no progresso seguinte;
  - Para entradas com path traversal (`../secret`, `/etc/passwd`, `..\outside`), a operação é rejeitada deterministicamente sem ler nem gravar fora de `.tmp/tasks/`.

### Cenário 3: Expiração Segura de `.tmp/` (`tmp_clean`) Preservando Tarefas Ativas e Respeitando `dry_run`
- **Dado (Given):** O diretório `.tmp/` contém caches antigos (ex.: `.tmp/external-context/` acima de `external_days`), pastas de tarefas concluídas acima de `task_days` e pastas de tarefas cujo `task.json` ou subtarefa possui status `active` ou `in_progress`.
- **Quando (When):** `tmp_clean` (ou `suite-cli tmp clean`) é invocado com `dry_run=True` e posteriormente com `dry_run=False`.
- **Então (Then):**
  - Com `dry_run=True`, o plano lista exatamente os alvos elegíveis à remoção e os itens preservados sem apagar nenhum arquivo em disco;
  - Com `dry_run=False`, remove apenas os itens expirados e não-ativos, preservando integralmente tarefas `active`/`in_progress` e qualquer conteúdo fora de `.tmp/`.

### Cenário 4: Validação de Links Relativos Markdown no `tools/dev.py check` Ignorando Blocos de Código e URLs Externas
- **Dado (Given):** Arquivos Markdown no escopo (`docs/`, `specs/`, `skills/`, `agents/`, `rules/` e `README.md`) contendo links relativos válidos, links relativos quebrados, âncoras internas (`#secao`), URLs externas (`http://`, `https://`, `mailto:`, `file://`) e exemplos de links dentro de blocos de código cercados (`` ``` `` e `~~~`).
- **Quando (When):** `audit_markdown_links` é executado diretamente ou via `python tools/dev.py check`.
- **Então (Then):**
  - Links dentro de blocos cercados, URLs externas e âncoras puras `#...` são ignorados sem falsos positivos;
  - Links relativos com âncora (`arquivo.md#secao`) validam a existência do arquivo alvo após resolução POSIX relativa ao arquivo de origem;
  - Qualquer link relativo apontando para destino inexistente falha com arquivo, linha e destino quebrado reportados claramente.

### Cenário 5: Catálogo Sincronizado (11 Agentes, 14 Skills, 16 Ferramentas MCP/CLI) e Contratos de `doc-writer` e `parallel-execution`
- **Dado (Given):** O repositório atualizado com `agents/doc-writer.md`, `skills/parallel-execution/SKILL.md`, `plugin.json`, `README.md`, `rules/AGENTS.md`, `docs/ARCHITECTURE.md`, `mcp_tools_catalog.py`, `mcp_server.py` e `suite_cli.py`.
- **Quando (When):** As suítes de sincronia (`tests/test_manual_and_catalog_sync.py`) e contratos (`tests/test_prompt_contracts.py`) executam `100%` in-process.
- **Então (Then):**
  - São validados exatamente os **11 agentes**, **14 skills** e **16 ferramentas MCP** espelhadas no CLI;
  - `agents/doc-writer.md` declara `subagent: true`, `inheritMcp: false` e regras de documentação viva, acessibilidade Mermaid + lista numerada e validação de links;
  - `skills/parallel-execution/SKILL.md` documenta ondas paralelas via `suite-cli tasks ready`, disjunção de arquivos ou `Workspace="share"`, barreira de sincronização e certificação unificada final.

### Cenário 6: Evoluções de `context-manager`/`context-setup`, `external-scout`/`external-research` e Orçamento de Tokens/Linhas dos Prompts
- **Dado (Given):** Os prompts atualizados de `agents/*.md`, `skills/*/SKILL.md` e `rules/AGENTS.md`.
- **Quando (When):** `tests/test_prompt_contracts.py` audita os contratos comportamentais e o orçamento de linhas/tokens (`markdown_link_policy`).
- **Então (Then):**
  - `context-manager` e `context-setup` cobrem explicitamente `harvest` (`decisions-log.md` e `living-notes.md`), `compress` (`< 200` linhas) e verificação de limite;
  - `external-scout` e `external-research` documentam suporte opcional e gracioso a Context7 com fallback para `search_web`, `.metadata.json` e TTL de 7 dias;
  - Todos os prompts preservam fronteiras de ferramentas, sandbox read-only de revisores/scouts, 5 Movimentos, `**Decided**`, links válidos e permanecem dentro do orçamento definido de linhas e tokens em `< 20ms` in-process sem rede ou LLM.

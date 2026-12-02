# Proposal 0007: Evolução de Execução Paralela, Documentação Viva, Gestão `.tmp/`, Validação de Links Markdown e Evals Comportamentais

- **Status:** Accepted
- **Data:** 2026-11-29

## 1. Contexto e Problema (Por quê)
Com a consolidação da malha de presença, dos gates de verificação e das ferramentas MCP/CLI nas Specs 0001–0006, restavam cinco lacunas operacionais no ciclo de engenharia multi-agente:

1. **Orquestração paralela sem grafo verificável de subtarefas:** Faltava um mecanismo determinístico em `.tmp/tasks/<feature>/` para validar dependências DAG, impedir ciclos, calcular lotes `ready` com disjunção estrita de arquivos entre subagentes e registrar conclusão sem corromper entregas concorrentes.
2. **Acúmulo de artefatos efêmeros em `.tmp/`:** Faltava uma política pura e um comando padronizado (`tmp_clean` / `suite-cli tmp clean`) para expirar caches e tarefas concluídas preservando tarefas `active`/`in_progress` e suportando `dry_run`.
3. **Ausência de papel especialista em documentação viva e validador determinístico de links Markdown:** Alterações estruturais precisavam de um agente dedicado (`doc-writer`) e de verificação automatizada no `tools/dev.py check` para impedir links relativos quebrados em `docs/`, `specs/`, `skills/`, `agents/`, `rules/` e `README.md`.
4. **Crescimento silencioso de prompts e contexto MVI sem manutenção contínua:** `context-manager` precisava de operações explícitas de colheita (`harvest`) e compactação (`compress`) abaixo de 200 linhas, `external-scout` precisava suportar documentação estruturada via Context7 de forma opcional e graciosa com fallback para `search_web`, e os prompts precisavam de enxugamento de tokens preservando 100% dos contratos.
5. **Ausência de harness enxuto de evals comportamentais in-process:** Era necessário validar automaticamente os contratos de todos os agentes, skills, fronteiras read-only, 5 Movimentos, `**Decided**`, links Markdown e orçamento de linhas/tokens sem depender de rede ou chamadas externas a LLM.

## 2. Condições de Sucesso (`**Decided**`)
- **Decided (Atualiza Proposals 0001 e 0006):** Evolui o catálogo oficial do `agent-engineering-suite`:
  - **Agentes:** de 10 para **11 agentes**, adicionando `agents/doc-writer.md` (`subagent: true`, `inheritMcp: false`, focado em documentação viva, acessibilidade Mermaid + lista numerada textual e integridade de links).
  - **Skills:** de 13 para **14 skills**, adicionando `skills/parallel-execution/SKILL.md` (ondas paralelas com `suite-cli tasks ready`, `Workspace="share"` ou arquivos estritamente disjuntos, barreira de sincronização e certificação unificada).
  - **Ferramentas MCP e CLI espelho:** de 12 para **16 ferramentas MCP**, adicionando `tasks_status`, `tasks_ready`, `tasks_complete` e `tmp_clean` (equivalentes CLI: `suite-cli tasks status|ready|complete` e `suite-cli tmp clean`).
- **Decided (Novos Módulos Python com Gate U7 Estrito):** Todo módulo Python novo declara `# Role:` nas 5 primeiras linhas, respeita o teto de `<= 250` linhas, proíbe `utils`/`helpers`/`common`/`shared`/`misc` e mantém pureza absoluta (zero I/O) em `policy` e `value`:
  - `src/suite/policies/task_graph_policy.py` (`Role: policy`);
  - `src/suite/policies/markdown_link_policy.py` (`Role: policy`);
  - `src/suite/adapters/tmp_workspace_adapter.py` (`Role: adapter`);
  - `src/suite/services/task_workspace_service.py` (`Role: service`).
- **Decided (Validador de Links Markdown no `tools/dev.py check`):** `tools/dev.py` delega para `audit_markdown_links` (preservando `<= 250` linhas em `tools/dev.py`), validando todos os links relativos em `docs/`, `specs/`, `skills/`, `agents/`, `rules/` e `README.md`.
- **Decided (Evoluções de Contexto, Pesquisa Externa e Otimização de Tokens):**
  - `context-manager` + `context-setup` adicionam operações `harvest` (extrair aprendizados para `decisions-log.md` e `living-notes.md`), `compress` (manter `< 200` linhas) e validação de limite.
  - `external-scout` + `external-research` suportam opcional e graciosamente Context7 (docs estruturadas) com fallback transparente para `search_web` e cache local com `.metadata.json` e TTL de 7 dias.
  - `agents/*.md`, `skills/*/SKILL.md` e `rules/AGENTS.md` passam por otimização de tokens preservando 100% dos contratos comportamentais e operacionais.
- **Decided (Harness Enxuto de Evals Comportamentais):** `tests/test_prompt_contracts.py` executa 100% in-process (`< 20ms`, zero rede e zero LLM), validando os contratos dos 11 agentes, 14 skills, fronteiras de ferramentas, sandbox read-only, 5 Movimentos, `**Decided**`, links Markdown sem quebra e orçamento de linhas/tokens dos prompts.

## 3. Não-Objetivos (Out of Scope)
- Executar avaliações end-to-end contra modelos LLM remotos ou APIs externas em CI/testes locais.
- Tornar SDK ou chave de API do Context7 dependência obrigatória da suíte.
- Criar diretórios legados `commands/` ou workflows depreciados fora do modelo `skills/<name>/SKILL.md`.
- Reabrir ou flexibilizar os limites de tamanho (`<= 250` linhas), pureza de `policy`/`value` ou o orçamento total de latência (`<= 25.0s`) da suíte.

## 4. Alternativas Rejeitadas (`Rejected`)
- **Rejected:** Portar `evals/framework` acoplado ao `@opencode-ai/sdk` / LLM externo — quebraria determinismo, introduziria dependência de rede/credenciais e violaria o orçamento de latência `<= 25s` da suíte local.
- **Rejected:** Embutir parser de links Markdown diretamente em `tools/dev.py` — `tools/dev.py` já está em 249/250 linhas e violaria o teto estrito de 250 linhas e a separação `policy`/`adapter`/`service`/`controller`.
- **Rejected:** Adicionar dependência obrigatória de SDK ou API key do Context7 em `requirements.txt` — quebraria instalações limpas offline/sem chave e violaria o princípio de fallback gracioso.
- **Rejected:** Criar pasta `commands/` ou workflows legados — padrão depreciado no host em favor de `skills/<name>/SKILL.md` com descoberta semântica e invocação nativa.
- **Rejected:** Misturar gerenciamento de tarefas `.tmp/` em `verification_service.py` ou `presence_service.py` — violaria coesão de responsabilidade única e estouraria o limite de 250 linhas dos serviços existentes.

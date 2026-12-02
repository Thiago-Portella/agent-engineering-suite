# Proposal 0008: Autonomia Invisível de Contexto MVI, Diagnóstico de Workspace, Trilha Auditável de Sessões e Commit Pós-Certificação

- **Status:** Accepted
- **Data:** 2026-12-02

## 1. Contexto e Problema (Por quê)
Embora a suíte já disponha de malha de presença, verificação multi-stack, grafo DAG de tarefas paralelas e catálogo de 11 agentes, 14 skills e 16 ferramentas (Specs 0001–0007), usuários leigos em engenharia de agentes ainda enfrentam cinco atritos operacionais relevantes:

1. **Dependência de cerimônia manual para contexto MVI:** Projetos sem `.agents/context/` exigiam que o humano soubesse pedir inicialização, colheita de aprendizados ou compactação, além de expor jargões internos de agentes e protocolos na conversa.
2. **Ausência de validação estática de MVI e diagnóstico único do workspace:** Faltavam uma política pura para auditar limites `< 200` linhas, cabeçalhos padronizados, links de `navigation.md`, `Codebase References` e sincronia completa do catálogo, bem como um comando único (`workspace_doctor` / `suite-cli doctor`) que checasse MVI, `.venv`, `.tmp/` expirado e `presence_mesh.db`.
3. **Falta de sinalização silenciosa na abertura da sessão:** Ao iniciar em um workspace sem MVI ou com alertas relevantes, o hook `SessionStart` não fornecia um hint enxuto de 1 linha ao agente para disparar a organização silenciosa em segundo plano.
4. **Rastreabilidade inconsistente entre tarefas pequenas e grandes:** Entregas de 1 a 3 arquivos não tinham uma trilha auditável padronizada e isolada em `.tmp/sessions/{session-id}/.manifest.json` protegida contra limpeza prematura e path traversal.
5. **Descoberta ad-hoc de padrões e fechamento Git manual:** Antes de criar módulos novos faltava um modo estruturado de *Pattern Matrix* no `context-scout`, e após a certificação completa (`suite-cli verify` + revisões `APPROVED`) o usuário ainda precisava redigir commits manualmente ou lidar com conflitos de arquivos entre entregas paralelas.

## 2. Condições de Sucesso (`**Decided**`)
- **Decided (Autonomia 100% Silenciosa de MVI e Linguagem Humana Simples):**
  - Quando o workspace não possui `.agents/context/`, o `orchestrator` dispara automaticamente o `context-manager` em segundo plano para criar o núcleo enxuto de *Project Intelligence* (`navigation.md`, `project-intelligence.md` com ponte negócio↔técnica e `Codebase References`, `decisions-log.md`, `living-notes.md` e `.oac.json`), todos abaixo de `200` linhas e com cabeçalho padronizado de prioridade, versão e data — sem perguntar nem expor jargão técnico ao usuário.
  - Ao encerrar entregas grandes, o `orchestrator` aciona `harvest` automaticamente em segundo plano; toda comunicação voltada ao usuário usa linguagem humana simples, escolhendo automaticamente o modo leve (*Approach* para `1–3` arquivos) versus o fluxo completo (`>= 4` arquivos).
- **Decided (Validador Estático MVI + `workspace_doctor` / `suite-cli doctor`):**
  - `src/suite/policies/context_mvi_policy.py` (`# Role: policy`) valida `< 200` linhas, cabeçalhos padronizados (prioridade/versão/data), links relativos de `navigation.md` e `Codebase References`, além da sincronia integral do catálogo (`11` agentes, `15` skills, `rules/AGENTS.md`, `agents/orchestrator.md`, `plugin.json` e `README.md`).
  - `workspace_doctor` (`suite-cli doctor --workspace .`) diagnostica saúde de MVI, integridade de `$PLUGIN_DATA/.venv`, itens expirados em `.tmp/` (caches, tarefas e sessões concluídas) e integridade do SQLite `presence_mesh.db`.
- **Decided (Hint Discreto de 1 Linha no `SessionStart`):**
  - Quando `workspacePaths` trouxer um workspace válido sem `.agents/context/` ou com alertas relevantes de saúde, `SessionStart` injeta exatamente um hint enxuto de 1 linha orientado ao agente.
  - Quando `workspacePaths` for vazio ou ausente, `SessionStart` preserva estritamente o retorno `{}` para manter 100% de compatibilidade com os testes e contratos existentes.
- **Decided (Trilha Auditável Universal em `.tmp/sessions/{session-id}/.manifest.json`):**
  - Toda tarefa — inclusive edições de apenas 1 arquivo — cria, atualiza e fecha seu bundle isolado em `.tmp/sessions/{session-id}/.manifest.json` via `session_bundle` (`suite-cli session init|update|close`) com proteção rígida anti-path-traversal.
  - `tmp_clean` (`suite-cli tmp clean`) protege integralmente sessões com status `active` e remove apenas sessões concluídas expiradas segundo `--session-days` (default `7`).
- **Decided (Modo *Pattern Matrix* no `context-scout`):**
  - `agents/context-scout.md` ganha o modo *Pattern Matrix* para mapear `2–3` implementações canônicas existentes (papel, convenções, assinaturas e testes de referência) antes da criação de módulos novos, sem adicionar um 12º agente.
- **Decided (15ª Skill `smart-commit-worktrees` com Commit Automático Pós-Certificação):**
  - Adiciona `skills/smart-commit-worktrees/SKILL.md` (15ª skill do catálogo): após `suite-cli verify` (`exit 0`) e revisões `APPROVED`, delega ao `coder` a criação automática de um *Conventional Commit* limpo (com pré-checagem obrigatória de zero segredos e árvore/staging coerente, sem perguntar ao usuário).
  - Solicita confirmação em linguagem simples **apenas** antes de executar `git push`, e utiliza `git worktree` de forma invisível exclusivamente quando houver conflito de arquivos entre entregas paralelas.
- **Decided (Paridade Total 18 Ferramentas MCP <-> CLI, 11 Agentes e 15 Skills):**
  - Expande o catálogo de `16` para **18 ferramentas MCP** com paridade 1-para-1 no CLI: adiciona `workspace_doctor` (`suite-cli doctor`) e `session_bundle` (`suite-cli session init|update|close`), mantendo exatamente **11 agentes** e evoluindo para **15 skills**.

## 3. Não-Objetivos (Out of Scope)
- Executar `git push` automático sem confirmação explícita do usuário em linguagem simples.
- Criar um 12º agente dedicado apenas para *Pattern Matrix* ou para operações Git.
- Usar `git worktree` para tarefas simples sem conflito de arquivos entre fluxos paralelos.
- Alterar o comportamento `{}` do hook `SessionStart` quando `workspacePaths` estiver vazio.
- Flexibilizar o teto de `<= 250` linhas por módulo Python novo, a pureza zero-I/O de módulos `policy`/`value` ou o orçamento total de latência da suíte.

## 4. Alternativas Rejeitadas (`Rejected`)
- **Rejected:** Criar um 12º agente especialista em *Pattern Matrix* — aumentaria custo de coordenação e superfície de prompts sem necessidade; o `context-scout` já detém o mandato read-only de descoberta de código e absorve o modo nativamente.
- **Rejected:** Pedir permissão explícita ao usuário antes de criar `.agents/context/` ou antes de criar commit local pós-certificação — gera fadiga de aprovação e expõe jargão técnico a usuários leigos; o commit local é reversível e só `git push` tem impacto remoto irreversível.
- **Rejected:** Misturar validação de MVI, manipulação de `.tmp/sessions/` e diagnóstico completo em `task_workspace_service.py` — violaria responsabilidade única e ultrapassaria o teto estrito de `250` linhas.
- **Rejected:** Emitir hint no `SessionStart` mesmo sem `workspacePaths` — quebraria o contrato existente de retorno `{}` e introduziria ruído em sessões sem workspace associado.
- **Rejected:** Permitir que `tmp_clean` apague sessões por idade ignorando status `active` — corromperia a trilha auditável de sessões em andamento.

# Behaviour Spec 0008: Autonomia Invisível de Contexto MVI, Diagnóstico de Workspace, Trilha Auditável de Sessões e Commit Pós-Certificação

## Exemplos Concretos de Uso (Aprovados pelo Humano)

```bash
# 1) Diagnóstico completo do workspace (MVI, .venv, .tmp/ expirado e presence_mesh.db):
bin/suite-cli doctor --workspace .

# 2) Ciclo completo da trilha auditável de sessão (.tmp/sessions/{session-id}/.manifest.json):
bin/suite-cli session init --workspace . --session-id sess-20261202-a1 --goal "Ajustar regra de desconto" --mode light
bin/suite-cli session update --workspace . --session-id sess-20261202-a1 --phase implementing --files src/pricing.py
bin/suite-cli session close --workspace . --session-id sess-20261202-a1 --status completed --summary "Certificado e commitado"

# 3) Limpeza segura em .tmp/ respeitando sessões ativas e retenção de sessões concluídas:
bin/suite-cli tmp clean --workspace . --external-days 7 --task-days 30 --session-days 7 --dry-run
bin/suite-cli tmp clean --workspace . --external-days 7 --task-days 30 --session-days 7
```

```json
// 4) Chamadas equivalentes via servidor MCP nativo (18 ferramentas com paridade CLI):
// workspace_doctor({"workspace": "."})
// session_bundle({"workspace": ".", "action": "init", "session_id": "sess-20261202-a1", "goal": "Ajustar regra de desconto", "mode": "light"})
// session_bundle({"workspace": ".", "action": "update", "session_id": "sess-20261202-a1", "phase": "implementing", "files": ["src/pricing.py"]})
// session_bundle({"workspace": ".", "action": "close", "session_id": "sess-20261202-a1", "status": "completed", "summary": "Certificado e commitado"})
// tmp_clean({"workspace": ".", "external_days": 7, "task_days": 30, "session_days": 7, "dry_run": true})
```

## Cenários Observáveis (Mapeados 1-para-1 em Testes Automatizados)

### Cenário 1: Validação Estática de Contexto MVI e Sincronia Completa do Catálogo (Positivo e Negativo)
- **Dado (Given):** Um workspace com `.agents/context/` contendo `navigation.md`, `project-intelligence.md` (com ponte negócio↔técnica e seção `Codebase References`), `decisions-log.md`, `living-notes.md` e `.oac.json`, ou variações defeituosas (arquivo com `>= 200` linhas, cabeçalho sem prioridade/versão/data, link quebrado em `navigation.md` ou referência inexistente em `Codebase References`), além dos artefatos de catálogo (`11` agentes, `15` skills, `rules/AGENTS.md`, `agents/orchestrator.md`, `plugin.json`, `README.md`).
- **Quando (When):** As políticas puras em `src/suite/policies/context_mvi_policy.py` avaliam os metadados e conteúdos coletados.
- **Então (Then):**
  - Caso positivo: todos os arquivos MVI abaixo de `200` linhas, com cabeçalho padronizado válido, links e `Codebase References` resolvidos e catálogo sincronizado em `11` agentes / `15` skills / `18` ferramentas retornam `ok: true` e zero violações;
  - Casos negativos: qualquer arquivo `>= 200` linhas, ausência de cabeçalho de prioridade/versão/data, link relativo quebrado em `navigation.md`, referência ausente em `Codebase References` ou divergência na contagem/listagem do catálogo gera violação estruturada indicando arquivo e motivo exato.

### Cenário 2: Diagnóstico Integrado via `workspace_doctor` e `suite-cli doctor` (Positivo, Negativo e Borda)
- **Dado (Given):** Um workspace alvo combinado com o estado local de `$PLUGIN_DATA/.venv`, `.tmp/` (caches, tarefas e sessões) e `presence_mesh.db`.
- **Quando (When):** O agente chama `workspace_doctor({"workspace": "."})` ou o terminal executa `bin/suite-cli doctor --workspace .`.
- **Então (Then):**
  - Retorna relatório JSON estruturado com seções explícitas para `mvi`, `venv`, `tmp_expired` e `presence_db`, além de resumo de severidade (`healthy`, `warning` ou `error`);
  - Caso de borda (projeto novo sem `.agents/context/`): reporta `mvi.status = "missing"` como alerta acionável sem lançar exceção nem criar arquivos colateralmente;
  - Caso negativo (`presence_mesh.db` corrompido ou `.venv` ausente/inválido): reporta falha determinística na seção correspondente sem interromper o diagnóstico das demais seções.

### Cenário 3: Hint Discreto de 1 Linha no `SessionStart` com Preservação de `{}` (Positivo e Borda)
- **Dado (Given):** O evento de hook `SessionStart` disparado em três situações: (a) `workspacePaths` vazio/ausente; (b) `workspacePaths` apontando para workspace válido sem `.agents/context/` ou com alerta relevante do diagnóstico; (c) `workspacePaths` apontando para workspace totalmente saudável com MVI íntegro.
- **Quando (When):** `lifecycle_service` processa o evento `SessionStart`.
- **Então (Then):**
  - Em (a), retorna estritamente `{}` (preservando 100% dos testes e contratos anteriores);
  - Em (b), injeta exatamente um hint discreto de 1 única linha (sem quebras de linha e sem jargão exposto ao usuário final) orientando o agente a inicializar/reparar o contexto silenciosamente;
  - Em (c), não injeta ruído desnecessário.

### Cenário 4: Trilha Auditável Universal de Sessões com Anti-Path-Traversal (Positivo, Negativo e Borda)
- **Dado (Given):** Um `session_id` válido (ex.: `sess-20261202-a1`) para uma tarefa de 1 arquivo ou entrega grande, ou identificadores maliciosos (`../escape`, `a/b`, `a\b`, `..`, string vazia).
- **Quando (When):** `session_bundle` ou `suite-cli session init|update|close` é invocado.
- **Então (Then):**
  - `init` cria `.tmp/sessions/<session_id>/.manifest.json` com `status = "active"`, `mode` (`light` ou `full`), timestamps UTC e trilha inicial;
  - `update` atualiza atomicamente fase, lista deduplicada de arquivos tocados e eventos sem apagar histórico prévio;
  - `close` transiciona `status` para `completed` (ou `aborted`), grava resumo final e carimbo de encerramento;
  - Caso negativo (path traversal ou `session_id` inválido): rejeita a operação deterministicamente com erro estruturado antes de tocar no sistema de arquivos;
  - Caso de borda (`update` ou `close` em sessão inexistente ou já fechada): retorna erro explícito sem criar diretórios órfãos nem corromper o manifesto.

### Cenário 5: Retenção Segura de Sessões no `tmp_clean` (Positivo e Borda)
- **Dado (Given):** `.tmp/sessions/` contendo: (a) sessão `active` criada há `30` dias; (b) sessão `completed` encerrada há `10` dias; (c) sessão `completed` encerrada há `2` dias.
- **Quando (When):** `tmp_clean` (`suite-cli tmp clean --session-days 7`) é executado com `dry_run=True` e depois `dry_run=False`.
- **Então (Then):**
  - Em `dry_run=True`, planeja remover apenas (b), lista (a) e (c) como preservadas e não remove nenhum arquivo do disco;
  - Em `dry_run=False`, remove somente (b), preservando integralmente a sessão `active` (a) independentemente da idade e a sessão recente (c).

### Cenário 6: Contratos Comportamentais de Autonomia Silenciosa, *Pattern Matrix* e `smart-commit-worktrees`
- **Dado (Given):** Os prompts e manifestos atualizados (`agents/orchestrator.md`, `agents/context-manager.md`, `agents/context-scout.md`, `skills/context-setup/SKILL.md`, `skills/smart-commit-worktrees/SKILL.md`, `rules/AGENTS.md`, `plugin.json`, `README.md`) e o par `mcp_tools_catalog.py` / `mcp_server.py` / `suite_cli.py`.
- **Quando (When):** As suítes de sincronia e contratos (`tests/test_manual_and_catalog_sync.py` e `tests/test_prompt_contracts.py`) executam `100%` in-process.
- **Então (Then):**
  - Confirmam exatamente **11 agentes**, **15 skills** e **18 ferramentas MCP** espelhadas no CLI;
  - `orchestrator.md` documenta inicialização e `harvest` silenciosos de MVI, linguagem humana simples sem jargão e roteamento automático entre modo leve (`Approach` em `1–3` arquivos) e fluxo completo (`>= 4` arquivos);
  - `context-scout.md` declara o modo *Pattern Matrix* (`2–3` implementações canônicas antes de criar módulos novos) preservando sandbox read-only;
  - `skills/smart-commit-worktrees/SKILL.md` exige `suite-cli verify` (`exit 0`) + revisões `APPROVED` antes do *Conventional Commit* automático via `coder` (com pré-checagem de zero segredos), exige confirmação simples **apenas** antes de `git push` e restringe `git worktree` invisível a conflitos de arquivos em entregas paralelas.

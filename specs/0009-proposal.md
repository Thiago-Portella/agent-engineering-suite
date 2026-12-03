# Proposal 0009: Autonomia Física de Sessões, Governança MCP Direta no `orchestrator` e Guardrail MVI no `Stop` Gate

- **Status:** Accepted
- **Data:** 2026-12-03

## 1. Contexto e Problema (Por quê)
A Spec 0008 consolidou o diagnóstico `workspace_doctor`, a trilha auditável de sessões em `.tmp/sessions/<id>/.manifest.json` e a autonomia silenciosa de contexto MVI. Contudo, a operação diária do `orchestrator` ainda apresentava três lacunas estruturais entre intenção documental e garantia física nos hooks:

1. **Ciclo de sessão ainda dependente de cerimônia manual:** O `orchestrator` precisava lembrar de delegar `suite-cli session init|update|close` ao `coder`/`task-manager` em cada etapa. Além de consumir turnos extras de subagentes, qualquer esquecimento deixava entregas sem manifesto em `.tmp/sessions/` ou com sessões presas em `active`.
2. **Desperdício de subagentes para consultas de governança da própria suíte:** Com `inheritMcp: false`, o `orchestrator` não conseguia consultar diretamente `workspace_doctor`, `tasks_status`, `tasks_ready`, `gate_status`, `presence_status` ou `session_bundle` via servidor MCP nativo `agent-engineering-suite`. Por outro lado, simplesmente habilitar `inheritMcp: true` sem guarda física no `PreToolUse` abriria acesso indevido a servidores MCP externos de outros plugins e à ferramenta `record_review_verdict` (exclusiva dos revisores independentes).
3. **Ausência de reforço físico para inicialização de contexto MVI sem gerar loop infinito:** O hint de 1 linha no `SessionStart` é apenas consultivo. Em repositórios Git sem `.agents/context/` nem `.oac.json`, edições reais de código podiam ser concluídas sem criar o núcleo mínimo de contexto MVI; em contrapartida, um bloqueio perpétuo no `Stop` Gate ou o bloqueio rígido de commit violaria a autonomia do usuário quando este escolhe não criar MVI ou adiar o commit.

## 2. Condições de Sucesso (`**Decided**`)
- **Decided (Ciclo *Lazy* Automático de `.tmp/sessions/<root_session_id>/.manifest.json` nos Hooks):**
  - `SessionStart` **não** cria diretórios nem arquivos no disco, preservando conversas somente-leitura, chats sem workspace e suítes de testes isoladas 100% limpas.
  - Na primeira ação real de trabalho (`PreToolUse`/`PostToolUse` de escrita/edição ou spawn de subagente via `invoke_subagent`/`run_workflow`) dentro de um workspace de projeto real (diretório contendo `.git` ou manifesto de projeto como `pyproject.toml`, `package.json`, `Cargo.toml` ou `go.mod`), o hook cria ou atualiza automaticamente `.tmp/sessions/<root_session_id>/.manifest.json`, registrando fase atual, subagentes acionados e arquivos tocados deduplicados.
  - Quando o `Stop` Gate aprova o encerramento (`decision == "allow"`), o hook fecha automaticamente o manifesto ativo com `status = "completed"` de forma estritamente idempotente (no-op se inexistente ou já fechado).
- **Decided (Governança MCP Direta no `orchestrator` com Allowlist Física no `PreToolUse`):**
  - `agents/orchestrator.md` declara `inheritMcp: true`, mantendo a proibição de `write_file`/`edit_file`/`run_command` e **sem** listar `call_mcp_tool` manualmente no frontmatter (o runtime injeta ferramentas MCP automaticamente quando `inheritMcp: true`).
  - Em sessões identificadas como `orchestrator` — seja pelo campo explícito `agentName`/`agentRole` do payload do hook, seja por inferência segura de sessão raiz que já chamou `invoke_subagent` sem nunca editar arquivos diretamente — o `PreToolUse` aplica allowlist física liberando **17 das 18 ferramentas do servidor `agent-engineering-suite`** e bloqueando com `decision: "deny"`:
    - `record_review_verdict` (reservada exclusivamente a `spec-reviewer` e `security-reviewer`);
    - **todos** os servidores MCP externos de outros plugins (que continuam exigindo especialista externo no 1º Degrau ou `define_subagent(EnableMCPTools=true)` no 3º Degrau).
  - Sessões do **agente padrão livre** (`main` sem perfil `orchestrator`) **não** têm MCPs externos bloqueados.
- **Decided (Guardrail Inteligente de MVI 1 Vez no `Stop` Gate + Lembrete Não-Bloqueante de Commit):**
  - Quando houver edição real de código em um repositório Git sem `.agents/context/` nem `.oac.json`, o `Stop` Gate bloqueia **exatamente uma única vez** por sessão raiz (`mvi_guard_prompted` persistido em SQLite), orientando o `orchestrator` a acionar `context-manager` (`init` silencioso) antes de encerrar. Na segunda tentativa de encerramento, o gate não rebloqueia, evitando loop infinito caso o usuário opte por não criar MVI.
  - O fluxo de commit pós-certificação (`smart-commit-worktrees`) permanece **não-bloqueante** no `Stop` Gate, emitindo apenas lembrete opcional quando aplicável e respeitando quando o usuário pedir para não comitar ainda.

## 3. Não-Objetivos (Out of Scope)
- Criar arquivos em `.tmp/sessions/` durante `SessionStart` ou em diretórios avulsos sem marcador de projeto real (`.git` ou manifesto de linguagem).
- Bloquear servidores MCP externos no agente padrão livre (`main` sem perfil `orchestrator`).
- Liberar `write_file`, `edit_file`, `run_command` ou `record_review_verdict` para o `orchestrator`.
- Tornar o commit Git obrigatório ou bloqueante no `Stop` Gate.
- Alterar o catálogo de `11` agentes, `15` skills e `18` ferramentas MCP ou flexibilizar o teto de `<= 250` linhas por módulo de produção e a pureza zero-I/O das policies.

## 4. Alternativas Rejeitadas (`Rejected`)
- **Rejected:** Criar `.tmp/sessions/<root_session_id>/.manifest.json` imediatamente no `SessionStart` — sujaria diretórios temporários em perguntas somente-leitura, auditorias passivas e testes automatizados que disparam `SessionStart` sem ação real de trabalho.
- **Rejected:** Manter `inheritMcp: false` no `orchestrator` e exigir delegação via CLI para toda consulta de governança — desperdiça subagentes para leituras simples (`workspace_doctor`, `tasks_status`, `gate_status`, `presence_status`) e aumenta latência e custo de orquestração.
- **Rejected:** Liberar `inheritMcp: true` no `orchestrator` confiando apenas em instrução textual no prompt — sem allowlist física no `PreToolUse`, o orquestrador poderia invocar `record_review_verdict` ou ferramentas MCP de outros plugins, quebrando separação de papéis e o roteamento em 4 Degraus.
- **Rejected:** Listar `call_mcp_tool` manualmente em `tools:` do frontmatter de `agents/orchestrator.md` — desnecessário e frágil, pois o runtime injeta o canal MCP automaticamente via `inheritMcp: true`.
- **Rejected:** Bloquear indefinidamente no `Stop` Gate enquanto `.agents/context/` não existir ou enquanto houver alterações sem commit — criaria loop infinito quando o usuário escolhe explicitamente manter o repositório sem MVI ou revisar o diff antes de comitar.

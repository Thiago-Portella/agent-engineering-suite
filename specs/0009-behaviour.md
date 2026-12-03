# Behaviour Spec 0009: Autonomia Física de Sessões, Governança MCP Direta no `orchestrator` e Guardrail MVI no `Stop` Gate

## Exemplos Concretos de Uso (Aprovados pelo Humano)

```json
// 1) PreToolUse no orchestrator: governança nativa liberada (17/18 ferramentas)
// Payload de entrada (hook pre-tool):
{
  "conversationId": "root-orch-01",
  "agentName": "orchestrator",
  "workspacePaths": ["."],
  "toolCall": {
    "name": "call_mcp_tool",
    "args": {
      "ServerName": "agent-engineering-suite",
      "ToolName": "workspace_doctor",
      "Arguments": {"workspace": "."}
    }
  }
}
// Retorno esperado: {"decision": "allow"}
```

```json
// 2) PreToolUse no orchestrator: bloqueio físico de record_review_verdict e MCP externo
// (a) Tentativa de assinar veredito diretamente:
{
  "conversationId": "root-orch-01",
  "agentName": "orchestrator",
  "toolCall": {
    "name": "call_mcp_tool",
    "args": {"ServerName": "agent-engineering-suite", "ToolName": "record_review_verdict"}
  }
}
// Retorno esperado:
// {"decision": "deny", "reason": "ORCHESTRATOR MCP GUARD: 'record_review_verdict' é exclusiva de spec-reviewer e security-reviewer."}

// (b) Tentativa de chamar servidor MCP externo de outro plugin:
{
  "conversationId": "root-orch-01",
  "agentName": "orchestrator",
  "toolCall": {
    "name": "call_mcp_tool",
    "args": {"ServerName": "chrome-devtools", "ToolName": "navigate_page"}
  }
}
// Retorno esperado:
// {"decision": "deny", "reason": "ORCHESTRATOR MCP GUARD: servidor MCP externo 'chrome-devtools' bloqueado no orchestrator; delegue a um especialista externo (1º Degrau) ou via define_subagent(EnableMCPTools=true) (3º Degrau)."}
```

```json
// 3) Ciclo lazy automático do manifesto em .tmp/sessions/<root_session_id>/.manifest.json:
// - SessionStart -> não cria .tmp/sessions/
// - 1º invoke_subagent("coder") ou edição em projeto real (.git ou pyproject.toml/package.json/Cargo.toml/go.mod)
//   -> cria/atualiza .tmp/sessions/root-orch-01/.manifest.json com status="active",
//      phase="delegating"|"implementing", subagents=["coder"] e files=[...] deduplicados
// - Stop Gate aprovado (decision == "allow")
//   -> fecha .tmp/sessions/root-orch-01/.manifest.json com status="completed" (idempotente)
```

```json
// 4) Stop Gate com Guardrail MVI (1 vez) + lembrete não-bloqueante de commit:
// - 1ª tentativa de encerrar após edição real de código em repo Git sem .agents/context/ nem .oac.json:
//   {"decision": "continue", "reason": "[SUITE STOP GATE — CONTEXTO MVI AUSENTE (AVISO ÚNICO)] ... acione context-manager (init silencioso) ..."}
// - 2ª tentativa na mesma sessão raiz (mesmo sem criar .agents/context/):
//   {"decision": "allow", "systemMessage": "... lembrete opcional de commit (smart-commit-worktrees) quando aplicável ..."}
```

## Cenários Observáveis (Mapeados 1-para-1 em Testes Automatizados)

### Cenário 1: Ciclo *Lazy* Automático de Sessão nos Hooks (Positivo, Negativo e Borda)
- **Dado (Given):** Um workspace de projeto real (contendo `.git` ou manifesto `pyproject.toml`/`package.json`/`Cargo.toml`/`go.mod`) e um diretório temporário avulso sem nenhum marcador de projeto.
- **Quando (When):** O despachante de ciclo de vida processa em sequência `SessionStart`, depois uma ação real de trabalho (`PreToolUse`/`PostToolUse` de escrita/edição ou `invoke_subagent`/`run_workflow`) e por fim `Stop` aprovado (`decision == "allow"`).
- **Então (Then):**
  - Após `SessionStart`, nenhum arquivo ou pasta `.tmp/sessions/` é criado no disco em nenhum dos dois cenários;
  - No workspace de projeto real, a primeira ação real cria `.tmp/sessions/<root_session_id>/.manifest.json` com `status = "active"`, registra fase, subagentes acionados e lista deduplicada de arquivos tocados em ações subsequentes;
  - Quando `Stop` retorna `decision == "allow"`, o manifesto é fechado automaticamente com `status = "completed"`; uma nova execução de `Stop` sobre sessão já fechada ou inexistente é estritamente idempotente (sem erro nem recriação);
  - Caso negativo/borda: no diretório avulso sem marcador de projeto real, nenhuma ação cria `.tmp/sessions/` colateralmente.

### Cenário 2: Allowlist Física de 17/18 Ferramentas MCP no `orchestrator` (Positivo e Negativo)
- **Dado (Given):** Uma sessão identificada como `orchestrator` (via campo explícito `agentName`/`agentRole = "orchestrator"` no payload) e o catálogo canônico de `18` ferramentas do servidor `agent-engineering-suite`, além de um servidor MCP externo (ex.: `chrome-devtools` ou `sound-intelligence`).
- **Quando (When):** `PreToolUse` avalia chamadas MCP (`call_mcp_tool` ou prefixo `mcp_<server>_<tool>`) para: (a) cada uma das `17` ferramentas permitidas do `agent-engineering-suite` (como `workspace_doctor`, `tasks_ready`, `gate_status`, `session_bundle`); (b) `record_review_verdict`; (c) qualquer ferramenta de servidor MCP externo.
- **Então (Then):**
  - Em (a), todas as `17` ferramentas nativas de governança retornam `decision == "allow"`;
  - Em (b), `record_review_verdict` retorna `decision == "deny"` explicando que a assinatura de veredito pertence exclusivamente a `spec-reviewer` e `security-reviewer`;
  - Em (c), qualquer servidor MCP externo retorna `decision == "deny"` orientando o uso de especialista externo (1º Degrau) ou `define_subagent(EnableMCPTools=true)` (3º Degrau).

### Cenário 3: Inferência Segura de Perfil `orchestrator` vs. Preservação do Agente Padrão Livre (`main`)
- **Dado (Given):** Duas sessões raiz sem campo explícito `agentName`/`agentRole` no payload: (a) sessão raiz A que já chamou `invoke_subagent` e nunca editou arquivos diretamente; (b) sessão raiz B (`main` livre) que nunca delegou como orquestrador puro ou já editou arquivos diretamente.
- **Quando (When):** Ambas tentam chamar uma ferramenta de servidor MCP externo no `PreToolUse`.
- **Então (Then):**
  - A sessão raiz A é inferida com segurança como perfil `orchestrator` (flag persistida em `session_runtime_flags`) e tem a chamada ao servidor MCP externo bloqueada com `decision == "deny"`;
  - A sessão raiz B (`main` livre) **não** tem servidores MCP externos bloqueados e recebe `decision == "allow"`, preservando integralmente o uso livre de plugins externos fora do perfil `orchestrator`.

### Cenário 4: Guardrail Inteligente de MVI (1 Vez) no `Stop` Gate sem Loop Infinito (Positivo e Borda)
- **Dado (Given):** Um repositório Git sem `.agents/context/` nem `.oac.json` onde houve edição real de código já verificada e aprovada nos gates obrigatórios (`dirty_code = False`, revisões satisfeitas quando exigidas).
- **Quando (When):** O `Stop` Gate (`NO_TOOL_CALL`) é avaliado pela 1ª vez na sessão raiz e, sem que `.agents/context/` seja criado, é avaliado pela 2ª vez na mesma sessão raiz.
- **Então (Then):**
  - Na 1ª avaliação, o `Stop` Gate retorna `decision == "continue"` orientando acionar `context-manager` (`init` silencioso) e grava `mvi_guard_prompted = 1` para a `root_session_id` em `session_runtime_flags`;
  - Na 2ª avaliação na mesma sessão raiz, como `mvi_guard_prompted` já está marcado, o `Stop` Gate retorna `decision == "allow"`, impedindo loop infinito;
  - Caso de borda: se o workspace já possuir `.agents/context/` ou `.oac.json`, ou se não for repositório Git, ou se não tiver havido edição real de código, o guardrail MVI não dispara na 1ª tentativa.

### Cenário 5: Lembrete Não-Bloqueante de Commit Pós-Certificação e Contrato de `agents/orchestrator.md`
- **Dado (Given):** Uma sessão raiz em repositório Git com código editado e certificado (gates obrigatórios satisfeitos) com alterações pendentes no working tree, e o arquivo `agents/orchestrator.md` atualizado.
- **Quando (When):** O `Stop` Gate conclui a avaliação com aprovação final (`decision == "allow"`) e a suíte contratual audita `agents/orchestrator.md`.
- **Então (Then):**
  - O `Stop` Gate **nunca** retorna `decision == "continue"` por ausência de commit: aprova com `decision == "allow"`, podendo anexar lembrete não-bloqueante discreto sobre `smart-commit-worktrees` quando aplicável (respeitando caso o usuário decida não comitar ainda);
  - `agents/orchestrator.md` declara `inheritMcp: true`, omite `write_file`/`edit_file`/`run_command` e não lista `call_mcp_tool` manualmente no frontmatter, documentando a governança MCP direta das `17` ferramentas permitidas e a delegação obrigatória para `record_review_verdict` e MCPs externos.

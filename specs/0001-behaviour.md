# Behaviour Spec 0001: Comportamentos Observáveis do `agent-engineering-suite`

## Exemplos Concretos de Uso (Aprovados pelo Humano)

```bash
# Instalação multiplataforma em 1 comando:
git clone https://github.com/Thiago-Portella/agent-engineering-suite.git ~/.gemini/config/plugins/agent-engineering-suite

# Uso via CLI espelho (subagentes inheritMcp: false e terminal):
bin/suite-cli status
bin/suite-cli presence status --workspace .
bin/suite-cli check-gates --file-path src/domain/order_policy.py
bin/suite-cli mutation-check --target-file src/suite/policies/stack_command_policy.py --test-command "python -m pytest"
bin/suite-cli telemetry scan .
bin/suite-cli update --now
```

```python
# Uso programático equivalente das ferramentas do servidor MCP / fachada de serviço:
status = suite_runtime.get_suite_status()
assert status["plugin_name"] == "agent-engineering-suite"
assert "plugin_data_dir" in status
```

## Cenários Observáveis (Casos Antes da Aceitação)

### Cenário 1: Despacho Unificado de `SessionStart` com Árvore Git Limpa
- **Dado (Given):** O plugin está instalado em um repositório Git limpo e `PLUGIN_DATA` aponta para um diretório externo isolado.
- **Quando (When):** O hook `SessionStart` recebe um payload válido com `conversationId` e `workspacePaths`.
- **Então (Then):** A sessão é registrada em `$PLUGIN_DATA/presence_mesh.db`, o disparo de bootstrap da `.venv` e de auto-update respeita o intervalo de 24h sem bloquear nem escrever qualquer arquivo dentro de `PLUGIN_ROOT`, e o stdout retorna JSON válido em milissegundos.

### Cenário 2: Auto-Update Silencioso Respeita Janela de 24h e Falha Offline Sem Erro
- **Dado (Given):** Um registro de atualização em `$PLUGIN_DATA/updater_state.json` com menos de 24h (ou um ambiente sem rede quando vencido).
- **Quando (When):** O verificador de atualização é acionado.
- **Então (Then):** Se `< 24h`, nenhum processo `git` é iniciado; se `>= 24h` e sem rede ou árvore suja, a falha é registrada apenas em `$PLUGIN_DATA/logs/updater.log` sem levantar exceção nem emitir saída no chat.

### Cenário 3: Prevenção de Colisão Multi-Agente no Mesmo Workspace (`PreToolUse`)
- **Dado (Given):** Dois chats de topo distintos (`conv-A` e `conv-B`) estão `ACTIVE` no mesmo diretório de trabalho sem `send_message` de alinhamento prévio.
- **Quando (When):** `conv-B` tenta executar `write_file` em um arquivo do projeto (fora de `artifactDirectoryPath`).
- **Então (Then):** O dispatcher retorna `{"decision": "deny"}` instruindo `conv-B` a alinhar com `conv-A` via `send_message`, e libera a escrita imediatamente após o registro do handshake.

### Cenário 4: Gate U7 e AST Multi-Linguagem no `PreToolUse`
- **Dado (Given):** Uma tentativa de criar ou editar código de produção em Python ou TypeScript/Rust/Go/C#.
- **Quando (When):** O arquivo novo omite `Role:`, excede 250 linhas, usa nome proibido (`utils.py`), contém comentário de changelog, `pytest.skip` / `it.skip` ou `policy` importando I/O (`os`, `subprocess`, `fs`, `net/http`).
- **Então (Then):** O dispatcher retorna `{"decision": "deny"}` listando todas as violações determinísticas antes de tocar o disco.

### Cenário 5: Gate `Stop` Multi-Stack Reconhece Suítes Completas e Rejeita Subconjuntos
- **Dado (Given):** Uma sessão editou código de produção em um workspace Python, Node/TS, Rust, Go ou .NET.
- **Quando (When):** O evento `Stop` (`NO_TOOL_CALL`) dispara antes de uma suíte completa (ou após um teste filtrado como `pytest -k foo` ou `cargo test foo`).
- **Então (Then):** O Gate retorna `{"decision": "continue"}` sugerindo o comando completo da stack detectada (`tools/dev.py check`, `pytest`, `npm test`, `cargo test`, `go test ./...`, `dotnet test`), e retorna `{"decision": "allow"}` assim que a suíte completa é registrada.

### Cenário 6: Paridade entre Servidor MCP e CLI Espelho (`suite-cli`)
- **Dado (Given):** Um projeto alvo no disco com módulos de código e/ou banco SQLite de telemetria.
- **Quando (When):** Os comandos `status`, `presence status`, `check-gates`, `telemetry scan`, `telemetry migrate-jsonl` e `telemetry verify` são chamados via CLI ou MCP.
- **Então (Then):** Ambos retornam estruturas JSON consistentes com perfis de software generalizados (`CLI_SERVICE`, `DESKTOP_GUI`, `BACKEND_API`, `WEB_APP`, `REALTIME_ENGINE`) sem depender de caminhos locais fixos.

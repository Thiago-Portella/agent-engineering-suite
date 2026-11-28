# Proposal 0005: Calibração Real do `Stop` Gate (`fullyIdle`, `invocationNum`, `ask_question`, Isolamento e Reset de Lote)

- **Status:** Accepted

## Problema Observado ao Vivo
Mesmo após a Spec 0004, a execução real no Antigravity revelou 5 lacunas no ciclo entre `PreInvocation`, `PreToolUse`, `PostToolUse` e `Stop`:

1. **`PreInvocation` dispara antes de cada chamada ao modelo no mesmo turno (`invocationNum > 1`):** `on_pre_invocation_gate` desarmava `async_wait_ts` inclusive após chamadas de tool no mesmo turno, apagando a espera reativa armada por `schedule`, `invoke_subagent`, `ask_question` ou `send_message` antes do `Stop` rodar.
2. **Ausência de leitura de `fullyIdle` no `Stop`:** quando `run_command` assíncrono ou outra tarefa em background estava em execução (`payload["fullyIdle"] is False`), `evaluate_stop_gate` bloqueava o encerramento do turno exigindo o comando que já estava rodando em background.
3. **Pergunta interativa ao usuário (`ask_question`) bloqueada pelo `Stop`:** ao invocar `ask_question` com pendência em disco, o agente precisa encerrar o turno para o usuário responder sem receber bloqueio falso do `Stop`.
4. **Contaminação cruzada de `run_command` entre chats paralelos no mesmo repositório:** quando um chat A rodava comando somente-leitura ou suíte completa via `run_command`, a janela de snapshot capturava edições simultâneas de outro chat B como escrita de shell de A, sujando e bloqueando A indevidamente.
5. **Acúmulo eterno de `touched_files` entre entregas já comitadas e contenção multi-agente:** em conversas longas que encerravam uma entrega (`dirty_code = 0` + `git commit`), a próxima edição herdava arquivos da entrega passada; além disso, sob concorrência multi-agente no Windows, o teto total de `15.0s` em `tools/dev.py check` e verificações repetidas via subprocesso pytest causavam falsos-negativos de latência.

## Condições e Alternativas Consideradas
- **Decided:** Respeitar `payload["fullyIdle"] is False` no `Stop`, desarmar `async_wait_ts` apenas em `invocationNum <= 1` no `PreInvocation`, incluir `ask_question` na espera reativa (`hooks.json` + `ASYNC_WAIT_TOOLS`), isolar `run_command` contra contaminação cruzada entre chats paralelos, e reiniciar o lote de `touched_files` quando uma árvore verificada (`dirty_code == 0`) tiver seus arquivos anteriores já comitados no Git.
- **Decided (Atualiza Spec 0003):** Com aprovação humana explícita, elevar `max_total_suite_sec` em `tools/dev.py check` e `rules/AGENTS.md` de `15.0s` para `25.0s` mantendo rigor `<= 4.0s` por teste e AST speed guard, e habilitar fast-path seguro `_PLAIN_RUNNER` em `verification_state_adapter.py` apenas para suítes Python puras sem `pytest`/`hypothesis`/`unittest` em workspaces efêmeros.
- **Rejected:** Liberar `Stop` sempre que houver qualquer sessão filha registrada como `ACTIVE` em `agent_sessions` — abriria brecha de falso-verde se um subagente travasse sem emitir `Stop` ou ficasse registrado como `ACTIVE` sem espera armada pela raiz.
- **Rejected:** Liberar o `Stop` usando `continuationActive == True` — permitiria falso-verde caso o modelo ignorasse um bloqueio e encerrasse sem verificar o código.
- **Rejected:** Desarmar `async_wait_ts` apenas por temporizador fixo curto — quebraria turnos em que o modelo demora alguns segundos entre tool call e resposta final.

## Escopo
- Documentação Spec 0005 em `specs/0005-{proposal,behaviour,tech}.md` e atualização do teto em `specs/0003-{proposal,tech}.md`.
- Configuração e regras: `hooks.json`, `tools/dev.py`, `rules/AGENTS.md` e `agents/orchestrator.md`.
- Adaptação em `src/suite/adapters/verification_store_adapter.py`, `src/suite/adapters/verification_state_adapter.py` e `src/suite/services/verification_service.py` (`<= 250` linhas).
- Testes determinísticos em `tests/test_stop_gate_calibration.py` e `tests/test_manual_and_catalog_sync.py`.

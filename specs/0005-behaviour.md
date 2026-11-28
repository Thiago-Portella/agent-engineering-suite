# Behaviour Spec 0005: `fullyIdle`, `invocationNum`, `ask_question`, Isolamento e Reset Pós-Commit

## Exemplos Concretos de Uso (Aprovados pelo Humano)

```python
# 1) Ciclo real do Antigravity após send_message / schedule / ask_question no mesmo turno:
dispatch_hook_event("pre-tool", {"conversationId": "root", "toolCall": {"name": "ask_question", "args": {}}})
dispatch_hook_event("pre-invocation", {"conversationId": "root", "invocationNum": 2})  # pós-tool do mesmo turno!
assert dispatch_hook_event("stop", {"conversationId": "root", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}

# 2) Background task rodando (fullyIdle=False) permite esperar sem bloquear:
assert dispatch_hook_event("stop", {"conversationId": "root", "terminationReason": "NO_TOOL_CALL", "fullyIdle": False}) == {"decision": "allow"}

# 3) Quando o wakeup real chega num NOVO turno (invocationNum == 1) e background já terminou (fullyIdle == True):
dispatch_hook_event("pre-invocation", {"conversationId": "root", "invocationNum": 1})
assert dispatch_hook_event("stop", {"conversationId": "root", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})["decision"] == "continue"
```

## Cenários Observáveis (Mapeados em Testes Automatizados)

### Cenário 19: `invocationNum` Pós-Tool Preserva Espera de `schedule`, `ask_question` e `send_message`
- **Dado (Given):** A sessão raiz `r19` editou código deixando `dirty_code == True` e possui subagente na mesma árvore.
- **Quando (When):** Arma `schedule`, `ask_question` ou `send_message` intra-árvore no turno e o host dispara `PreInvocation(invocationNum=2)` / `PreInvocation(invocationNum=3)` antes da resposta final, seguido pelo wakeup real `PreInvocation(invocationNum=1)` (inclusive com resiliência a valor não numérico).
- **Então (Then):** Após `invocationNum > 1`, `Stop(fullyIdle=True)` retorna `{"decision": "allow"}` preservando `dirty_code=True`; após `invocationNum=1`, volta a retornar `continue`.

### Cenário 20: `fullyIdle == False` vs `fullyIdle == True` no `Stop` e Isolamento de `run_command` Paralelo
- **Dado (Given):** `r19` possui código pendente e `async_wait_ts == 0.0`, ou está executando `run_command` paralelo com outro chat de topo `peer-top` ativo no mesmo repositório.
- **Quando (When):** `Stop` dispara com `"fullyIdle": False` e depois `"fullyIdle": True`; ou `r19` roda `run_command("pytest -q")` enquanto um arquivo no disco é modificado ou registrado em `agent_touched_files` por `peer-top`.
- **Então (Then):** `Stop(fullyIdle=False)` retorna `allow` mantendo `dirty_code=True`; `Stop(fullyIdle=True)` retorna `continue`; e `run_command` somente-leitura/verificação nem escritas recentes de `peer-top` contaminam `touched_files`/`dirty_code` de `r19`.

### Cenário 21: Reset de Lote Pós-Commit em Conversas Longas
- **Dado (Given):** `r19` verificou 2 módulos de produção (`dirty_code == False`) e realizou `git commit` real preservando os arquivos comitados com `git status` limpo.
- **Quando (When):** Em uma nova entrega na mesma conversa, `r19` edita apenas `tests/test_only.py` (via `write_file` ou `run_command`).
- **Então (Then):** `mark_tree_dirty` reinicia `touched_files` contendo apenas o arquivo novo, limpa `new_prod_files` e `review_verdicts` da entrega anterior já comitada, e `get_tree_gate_status` reporta `requires_reviews == False`.

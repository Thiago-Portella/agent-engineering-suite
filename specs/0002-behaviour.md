# Behaviour Spec 0002: Comportamentos Zero-Falso-Verde, Revisão Assinada e Execução Silenciosa

## Exemplos Concretos de Uso (Aprovados pelo Humano)

```bash
# 1. Certificação completa sem filtros (roda na raiz do repo, checa cobertura de novos módulos e mutação AST em policy/value):
bin/suite-cli verify --workspace . --conv-id "<conv_id>"

# 2. Registro assinado de revisão independente por subagente (atrelado ao SHA-256 atual dos arquivos):
bin/suite-cli review-verdict --workspace . --conv-id "<sub_spec_id>" --reviewer-role spec-reviewer --verdict APPROVED --summary "Spec, Decided e <=250 linhas validados"
bin/suite-cli review-verdict --workspace . --conv-id "<sub_sec_id>" --reviewer-role security-reviewer --verdict APPROVED --summary "Zero injeção, race condition ou janela visível"

# 3. Inspeção do estado consolidado da árvore de sessão (dirty_code, revisões pendentes, digest atual):
bin/suite-cli gate-status --workspace . --conv-id "<conv_id>"
```

```python
# Equivalente via ferramentas do Servidor MCP (agent-engineering-suite):
verify_res = dispatch_mcp_tool("verify_full_suite", {"workspace": ".", "conv_id": "conv-root-1"})
assert verify_res["ok"] is True
assert verify_res["mutants_survived"] == 0

verdict_res = dispatch_mcp_tool(
    "record_review_verdict",
    {
        "workspace": ".",
        "conv_id": "conv-sub-spec-1",
        "reviewer_role": "spec-reviewer",
        "verdict": "APPROVED",
        "summary": "100% aderente à Spec e invariantes U7.",
    },
)
assert verdict_res["ok"] is True
assert len(verdict_res["files_digest"]) == 64
```

## Cenários Observáveis (Mapeados 1-para-1 em Testes Automatizados)

### Cenário 7: Bloqueio Permanente de Falso-Verde quando Testes Falham (`PostToolUse` + `Stop`)
- **Dado (Given):** Uma sessão editou código de produção marcando a árvore `root_session_id` como `dirty_code = True`.
- **Quando (When):** `run_command` dispara um comando de suíte completa (`pytest`), mas o `PostToolUse` recebe `"error": "exit status 1"` (ou o agente tenta encerrar repetidamente 5 vezes sem sucesso).
- **Então (Then):** `dirty_code` permanece `True` após o `PreToolUse` e após o `PostToolUse` com erro, e todas as 5 chamadas consecutivas ao `Stop` (`NO_TOOL_CALL`) retornam `{"decision": "continue"}` sem jamais desistir; somente após `PostToolUse` sem `"error"` (ou `verify_full_suite` com `ok: True`) o `Stop` libera `{"decision": "allow"}`.

### Cenário 8: Sincronia na Árvore `root_session_id` e Gate Escalonado por Impacto com Anti-Spoofing
- **Dado (Given):** O agente coordenador (`conv-root`) delega ao subagente `coder` (`conv-coder`) a criação/edição de `>= 2` módulos de produção (ou 1 módulo novo).
- **Quando (When):** `test-engineer` (`conv-test`) certifica a suíte completa com sucesso, mas `conv-root` tenta encerrar sem revisões ou tenta falsificar `record_review_verdict` usando seu próprio `conv-root` (ou `conv-coder`).
- **Então (Then):** A tentativa de auto-aprovação é rejeitada (`ok: False`), o `Stop` de `conv-root` bloqueia exigindo `spec-reviewer` e `security-reviewer`; após `invoke_subagent` real para ambos e registro `APPROVED` sobre o SHA-256 atual dos arquivos, o `Stop` libera `allow` (e volta a bloquear imediatamente se qualquer arquivo for reeditado depois).

### Cenário 9: Sandbox Físico Somente-Leitura para Revisores e Batedores (`PreToolUse`)
- **Dado (Given):** Uma sessão subagente iniciada via `invoke_subagent(TypeName="spec-reviewer" | "security-reviewer" | "context-scout")`.
- **Quando (When):** O subagente tenta chamar `write_file`/`edit_file`, invocar outro subagente ou executar um comando mutável/destrutivo em `run_command` (`rm`, `git checkout`, `python -c "open(..., 'w')"`).
- **Então (Then):** O `PreToolUse` retorna `{"decision": "deny"}` preservando a pureza epistêmica e somente-leitura, enquanto permite comandos puros de inspeção (`git status`, `git diff`, `rg`, `pytest`, `suite-cli`).

### Cenário 10: Detecção de Escrita via Shell no `PostToolUse` e Rigor de `verify_full_suite`
- **Dado (Given):** Um agente cria um novo módulo Python `# Role: policy` (inclusive via `run_command`) com um teste superficial onde um mutante AST sobrevive (ou sem nenhum teste referenciando o novo módulo).
- **Quando (When):** O `PostToolUse` processa o comando de shell e em seguida `verify_full_suite` (`suite-cli verify`) é executado.
- **Então (Then):** O `PostToolUse` marca `dirty_code = True` automaticamente ao detectar o arquivo novo no workspace, e `verify_full_suite` reprova (`ok: False`) apontando a falta de cobertura ou o mutante sobrevivente, aprovando (`ok: True`) apenas quando os testes matam 100% dos mutantes gerados na raiz correta do repositório.

### Cenário 11: Auto-Reparo de `.venv` Sem `pip`, Filtro `WindowsApps` e Zero Janela Visível
- **Dado (Given):** Uma `.venv` corrompida sem `pip` e um ambiente Windows onde processos de background e ferramentas externas são invocados.
- **Quando (When):** `sync_venv_blocking` repara o ambiente e `tools/dev.py check` audita todo o código de `src/suite/`.
- **Então (Then):** A `.venv` restaura `pip` automaticamente (`ensurepip` ou recriação limpa), stubs `WindowsApps` são descartados na resolução de Python e 100% das invocações `subprocess` passam pelo adaptador silencioso (`CREATE_NO_WINDOW` + `SW_HIDE`, zero `DETACHED_PROCESS`).

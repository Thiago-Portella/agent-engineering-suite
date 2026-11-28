# Behaviour Spec 0004: Escopo de Sessão, Pausa Assíncrona e Precisão AST

## Exemplos Concretos de Uso (Aprovados pelo Humano)

```python
# 1. Pergunta somente-leitura em workspace sujo ou sem .git:
# touched_files == [] -> Stop libera imediatamente sem varrer arquivos legados!
res = dispatch_hook_event(
    "stop",
    {"conversationId": "ask-only", "workspacePaths": [dirty_ws], "terminationReason": "NO_TOOL_CALL"},
)
assert res == {"decision": "allow"}

# 2. Comentários válidos com código + justificativa passam no AST Guard:
assert validate_python_ast_guard(
    "scripts/setup_models.py",
    "import sys  # noqa: E402 - ajuste de sys.path antes do import\n",
) == []
assert validate_python_ast_guard("scripts/setup_models.py", "import sys  # noqa\n") != []

# 3. Coordenador dispara coder paralelo + schedule e encerra turno para aguardar retorno reativo:
# Enquanto espera assíncrona está armada neste turno, Stop permite a pausa mantendo dirty_code=True;
# no turno seguinte após wakeup (PreInvocation) ou conclusão dos filhos, Stop volta a exigir suíte + revisões.
```

## Cenários Observáveis (Mapeados 1-para-1 em Testes Automatizados)

### Cenário 14: Sessão Somente-Leitura Imune a Sujeira Pré-Existente e Estabilidade Pós-Commit
- **Dado (Given):** Um diretório sem `.git` contendo arquivos legados com `# noqa` nu / `except:` mudo (ou repositório Git com alterações pré-existentes não tocadas pela conversa).
- **Quando (When):** Uma sessão executa apenas leitura (`SessionStart` -> `Stop`) sem criar ou modificar arquivos; e, em outra sessão que editou e verificou 1 módulo, executa `git commit` alterando o status do repositório.
- **Então (Then):** A sessão somente-leitura recebe `{"decision": "allow"}` imediato no `Stop` sem erro no disco, e na sessão que editou código `get_tree_gate_status` mantém exatamente o mesmo `files_digest` SHA-256 após o commit.

### Cenário 15: Parser Exato de `# noqa:` e `# type: ignore[...]`
- **Dado (Given):** Código Python de produção contendo supressões com código específico e justificativa (`# noqa: E402 -- motivo`, `# noqa: E402 - motivo`, `# noqa: E402, F401 — motivo`, `# type: ignore[arg-type] - motivo`) versus supressões nuas (`# noqa`, `# noqa:`, `# type: ignore`) ou sem justificativa (`# noqa: E402`).
- **Quando (When):** `validate_python_ast_guard` audita cada variante.
- **Então (Then):** Apenas as variantes com código explícito e justificativa retornam lista vazia `[]`; supressões sem código ou sem explicação continuam bloqueadas.

### Cenário 16: Pausa Reativa Assíncrona sem Quebrar Trava Final (`PreInvocation` + `schedule` + Subagente)
- **Dado (Given):** O coordenador raiz editou código de produção (`dirty_code = True`), invocou `invoke_subagent` ou `schedule` no turno atual e encerra o turno (`NO_TOOL_CALL`) para aguardar o retorno reativo.
- **Quando (When):** O `Stop` executa durante a espera armada do turno atual e, posteriormente, o coordenador retoma em novo turno (`PreInvocation`) após conclusão dos filhos.
- **Então (Then):** A pausa reativa retorna `allow` uma única vez preservando `dirty_code = True` no SQLite; após o `PreInvocation` seguinte (ou conclusão dos subagentes sem espera ativa), o `Stop` volta a bloquear exigindo suíte completa e revisões independentes. Enquanto isso, `run_command` sem `PostToolUse` (Cenário 7) continua bloqueado no `Stop`.

### Cenário 17: Papel dos Subagentes Filhos no `Stop` e Agrupamento Completo de Erros no Disco
- **Dado (Given):** Um subagente `coder` modifica dois arquivos de produção (`mod_a.py` e `mod_b.py`), ambos com violações AST no disco ou ambos limpos.
- **Quando (When):** O subagente `coder` encerra (`Stop`) ou o coordenador passa pelo `Stop` com múltiplos arquivos defeituosos tocados.
- **Então (Then):** Havendo violações no disco, a mensagem do `Stop` reporta problemas agrupados de **todos** os arquivos afetados (sem esconder o segundo arquivo); estando os arquivos limpos em disco, o subagente filho recebe `allow` no `Stop` para devolver o resultado ao coordenador raiz, enquanto o `orchestrator` raiz continua obrigado a passar pela suíte completa e pelas revisões independentes.

### Cenário 18: `Overwrite=True` em Arquivo Existente e Executáveis Entre Aspas no Sandbox Read-Only
- **Dado (Given):** Um arquivo de produção existente no disco com 260 linhas é atualizado via `write_file(..., Overwrite=True)` diminuindo para 255 linhas (ou tentando inflar para 265 linhas), e um revisor `spec-reviewer` invoca `"C:\plug\bin\suite-cli.cmd" review-verdict ...` com aspas no executável.
- **Quando (When):** O `PreToolUse` valida ambas as chamadas.
- **Então (Then):** Reduzir arquivo legado existente (`260 -> 255`) é permitido (`allow`), inflar legado (`260 -> 265`) ou inflar arquivo abaixo de 250 para além de 250 é bloqueado (`deny`), e o comando `suite-cli.cmd` / `tools/dev.py` / `python.exe` com aspas em `argv[0]` é permitido (`allow`) no sandbox somente-leitura.

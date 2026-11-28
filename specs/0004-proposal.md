# Proposal 0004: Recalibração Determinística do `Stop` Gate, Escopo de Sessão e Precisão AST

## Problema Observado em Produção
A auditoria real da sessão *Missing Search Results in Studio* (`02f7df72-e4da-4f61-b4f1-740226d30031`) revelou seis descalibragens concretas no `Stop` Gate e nos AST Guards:

1. **Contaminação por arquivos não tocados pela sessão:** `collect_candidate_code_files` unia `touched_files` a `inspect_git_modified_code_files`, varrendo alterações pré-existentes de Git (ou `rglob("*")` completo em diretórios sem `.git`) até em perguntas 100% somente-leitura, e fazendo `git commit` alterar o `files_digest` pós-revisão.
2. **Falso-positivo em `# noqa: <CÓDIGO> — motivo`:** A regex `SUPPRESSION_COMMENT_RE` consumia `:` no grupo da diretiva, acusando comentários válidos com código explícito e explicação (`# noqa: E402 -- motivo` ou `# noqa: E402 - motivo`) como `# noqa: sem código específico`.
3. **Bloqueio de turnos intermediários reativos:** O `Stop` exigia verificação global mesmo quando o coordenador havia acabado de delegar a um subagente em background (`invoke_subagent` / `send_message`) ou armado um timer (`schedule`) aguardando wakeup assíncrono, forçando loops artificiais de polling.
4. **Visibilidade parcial de violações no disco:** `disk_violations[:8]` escondia arquivos adicionais com falha atrás das 8 primeiras linhas de um único arquivo.
5. **Classificação indevida de `Overwrite=True` em arquivo legado existente:** `write_file(..., Overwrite=True)` sobre arquivo pré-existente marcava `is_new=True` mesmo quando o arquivo já existia no disco.
6. **Bloqueio de executáveis entre aspas no sandbox read-only:** `QUOTED_STRING_RE` apagava `argv[0]` quando `suite-cli.cmd` ou `python.exe` vinham entre aspas.

## Escopo
- Restringir o escopo do `Stop` Gate, `verify_full_suite`, `record_review_verdict` e `gate_status` exclusivamente aos arquivos efetivamente tocados/alterados pela árvore `root_session_id` (`write_file`/`edit_file` ou diff real pré/pós `run_command`).
- Suportar pausa reativa legítima enquanto há subagente filho ativo ou `schedule` armado no turno atual, preservando `dirty_code = 1` para cobrança inabalável no encerramento final.
- Validar AST nos arquivos tocados quando subagente filho encerra, concentrando suíte global e revisões no agente raiz quando não houver espera pendente.
- Corrigir parser de `# noqa:` / `# type: ignore[...]`, agrupamento completo de violações no `Stop`, regra de `Overwrite=True` para arquivos legados e parsing de executáveis entre aspas no sandbox somente-leitura.

## Fora de Escopo
- Reabrir válvula de escape por número de tentativas de `Stop` (o bloqueio Zero-Falso-Verde sem bypass por contagem permanece intacto).
- Remover a exigência de suíte completa sem filtros ou de revisões `spec-reviewer` / `security-reviewer` em alterações não-triviais (`>= 2` arquivos de produção ou `>= 1` módulo novo).

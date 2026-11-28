# Proposal 0006: Comando de Barra `/update-plugin` para Atualização Sob Demanda da Suíte

- **Status:** Accepted
- **Data:** 2026-11-28

## 1. Contexto e Problema (Por quê)
Embora o `SessionStart` execute auto-update silencioso a cada 24h e o servidor MCP / CLI já ofereçam `suite_update` e `bin/suite-cli update --now`, faltava um comando de barra de primeira classe (`/update-plugin`) com runbook dedicado para que o usuário peça diretamente à IA no chat que atualize o plugin imediatamente e relate o diagnóstico de forma determinística.

## 2. Condições de Sucesso (`**Decided**`)
- **Decided (Atualiza Proposal 0001):** Evolui o catálogo oficial do `agent-engineering-suite` de 12 para **13 skills** limpamente nomeadas com a adição de `skills/update-plugin/SKILL.md` (`/update-plugin`).
- **Decided:** A skill `/update-plugin` atualiza exclusivamente o `agent-engineering-suite` acionando `suite_update` com `force=true` (via MCP `call_mcp_tool`) ou `bin/suite-cli update --now` (`bin\suite-cli.cmd update --now` no Windows), garantindo `git fetch --prune` + `git pull --ff-only` apenas em árvore limpa e sincronização/auto-reparo imediato de `$PLUGIN_DATA/.venv`.
- **Decided:** Proibido executar `git reset --hard`, `git checkout -- .` ou descartar alterações locais quando o retorno for `dirty_worktree`.

## 3. Não-Objetivos (Out of Scope)
- Atualizar plugins externos fora de `agent-engineering-suite` neste comando.

## 4. Alternativas Rejeitadas (`Rejected`)
- **Rejected:** Criar workflow legado em `.agents/workflows/update-plugin.md` — workflows legados foram depreciados no Antigravity em favor de `skills/<name>/SKILL.md`, que oferecem suporte nativo a `/update-plugin` e descoberta semântica.
- **Rejected:** Executar `git pull` direto via shell ignorando `suite_update` / `suite-cli update --now` — pularia o auto-reparo e sincronia de `$PLUGIN_DATA/.venv`, a persistência em `$PLUGIN_DATA/updater_state.json` e o adaptador silencioso `CREATE_NO_WINDOW`.

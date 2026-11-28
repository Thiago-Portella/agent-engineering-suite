# Behaviour Spec 0006: Comportamentos Observáveis do Comando `/update-plugin`

## Exemplo Concreto de Uso (Aprovado pelo Humano)

```text
# Acionamento direto pelo usuário no chat:
/update-plugin
```

```bash
# Chamada subjacente equivalente (MCP ou CLI espelho):
# MCP: suite_update({"force": true}) + suite_status({})
bin/suite-cli update --now
bin/suite-cli status
```

## Cenários Observáveis (Casos Antes da Aceitação)

### Cenário 1: Catálogo Sincronizado com 13 Skills e Contrato da Skill `update-plugin`
- **Dado (Given):** O pacote `agent-engineering-suite` contém `skills/update-plugin/SKILL.md`, `plugin.json`, `README.md` e `rules/AGENTS.md`.
- **Quando (When):** A suíte de sincronia (`tests/test_manual_and_catalog_sync.py`) valida o catálogo e os metadados.
- **Então (Then):** São reconhecidos exatamente os 10 agents e 13 skills (incluindo `update-plugin`), sem caminhos locais fixos, e `SKILL.md` declara `name: update-plugin`, `description:`, `suite_update`, `force`, `suite-cli` e `update --now`.

### Cenário 2: Atualização Sob Demanda Segura Ignorando Janela de 24h
- **Dado (Given):** O usuário digita `/update-plugin` ou pede à IA para atualizar o plugin no chat.
- **Quando (When):** A IA segue o fluxo operacional de `skills/update-plugin/SKILL.md`.
- **Então (Then):** É acionada checagem imediata (`force=true` / `--now`), `$PLUGIN_DATA/.venv` é verificada/sincronizada e o resultado (`updated` com `old_head -> new_head`, `up_to_date`, `dirty_worktree` sem descarte de mudanças locais, ou falha registrada em `$PLUGIN_DATA/logs/updater.log`) é relatado claramente.

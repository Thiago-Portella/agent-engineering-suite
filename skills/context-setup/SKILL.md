---
name: context-setup
description: Inicializa (init), colhe aprendizados (harvest) ou compacta (compress) a biblioteca de contexto modular MVI em .agents/context/ (navigation.md, decisions-log.md, living-notes.md e .oac.json) abaixo de 200 linhas.
---

# Context Setup (`init` | `harvest` | `compress`)

Mantém a biblioteca de contexto modular MVI (`.agents/context/`) enxuta e atualizada delegando ao subagente `context-manager`.

## Os 3 Modos Operacionais
1. **`init` (Setup Inicial):** Verifica se `.oac.json` ou `.agents/context/navigation.md` existem (confirmando sobrescrita) e extrai padrões reais do repositório (Recomendado) ou esqueleto mínimo.
2. **`harvest` (Colheita Pós-Entrega):** Extrai decisões arquiteturais e armadilhas concretas de entregas concluídas para `.agents/context/decisions-log.md` e `.agents/context/living-notes.md`.
3. **`compress` (Compactação MVI):** Identifica arquivos próximos de `200` linhas e os reescreve de forma densa preservando invariantes e decisões `**Decided**`.

## Fluxo Operacional
1. **Escolher Modo:** Determine `init`, `harvest` ou `compress` conforme o pedido (ou confirme via `ask_question` se ambíguo).
2. **Delegar ao `context-manager`:** Invoque `invoke_subagent(TypeName="context-manager", Role="Context Manager", Prompt=...)` passando workspace, modo e contexto da entrega (no modo `harvest`).
3. **Validar Integridade MVI:** Confirme `.oac.json` válido, referências ativas em `navigation.md` (incluindo `decisions-log.md` e `living-notes.md` quando criados) e todos os documentos estritamente `< 200` linhas.

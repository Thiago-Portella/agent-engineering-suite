---
name: context-setup
description: Inicializa ou atualiza a biblioteca de contexto modular MVI do projeto em .agents/context/ (com navigation.md e .oac.json), extraindo padrões reais do repositório atual.
---

# Context Setup

Organiza a estrutura de contexto modular MVI (`.agents/context/`) do projeto ativo delegando ao subagente `context-manager`.

## Fluxo Operacional
1. **Diagnosticar:** Verifique se `.oac.json` ou `.agents/context/navigation.md` já existem (confirmando antes qualquer sobrescrita).
2. **Confirmar Modo:** Pergunte se o usuário prefere **Extração automática do repositório (Recomendado)** ou **Esqueleto mínimo**.
3. **Delegar ao `context-manager`:** Chame `invoke_subagent(TypeName="context-manager", Role="Context Manager", Prompt=...)` passando o caminho do workspace e o modo escolhido.
4. **Validar:** Confirme `.oac.json` válido, links existentes em `navigation.md` e todos os documentos com `< 200` linhas.

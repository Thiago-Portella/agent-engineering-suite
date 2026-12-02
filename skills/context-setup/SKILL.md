---
name: context-setup
description: Inicializa (init), colhe aprendizados silenciosamente (harvest) ou compacta (compress) a biblioteca modular MVI Project Intelligence em .agents/context/ (navigation.md, project-intelligence.md, decisions-log.md, living-notes.md e .oac.json) abaixo de 200 linhas.
---

# Context Setup (`init` | `harvest` | `compress`)

Mantém a biblioteca de contexto modular MVI sob o padrão enxuto **Project Intelligence** (`.agents/context/`) atualizada e `< 200` linhas por arquivo delegando ao subagente `context-manager`.

## Núcleo Project Intelligence e Cabeçalho Obrigatório
- Arquivos canônicos (`< 200` linhas cada): `navigation.md`, `project-intelligence.md` (domínio de negócio, arquitetura técnica e seção `## Codebase References`), `decisions-log.md`, `living-notes.md` e `.oac.json` na raiz.
- Todo Markdown em `.agents/context/` exige nas primeiras 5 linhas:
  `<!-- Context: <cat> | Priority: <high|medium> | Version: 1.0 | Updated: YYYY-MM-DD -->`

## Os 3 Modos Operacionais
1. **`init` (Bootstrap Automático Silencioso ou Manual):** Quando acionado automaticamente pelo `orchestrator` em projeto sem `.agents/context/`, extrai padrões reais do código sem wizard interativo por letra e cria o núcleo *Project Intelligence* + `.oac.json`. Em execução manual sobre contexto já existente, confirma antes de sobrescrever.
2. **`harvest` (Colheita Contínua Silenciosa):** Ao encerrar entregas grandes (ou sob demanda), absorve silenciosamente aprendizados, resumos e decisões arquiteturais em `project-intelligence.md`, `decisions-log.md` e `living-notes.md`, compactando automaticamente qualquer arquivo próximo de `200` linhas.
3. **`compress` (Compactação MVI):** Identifica arquivos próximos de `200` linhas e os reescreve de forma densa preservando cabeçalhos padronizados, invariantes, decisões `**Decided**` e `Codebase References` válidas.

## Fluxo Operacional
1. **Escolher Modo:** Determine `init`, `harvest` ou `compress` (em bootstrap/harvest silenciosos do `orchestrator`, execute sem interromper o usuário).
2. **Delegar ao `context-manager`:** Invoque `invoke_subagent(TypeName="context-manager", Role="Context Manager", Prompt=...)` passando workspace, modo (`silent=true` quando automático) e resumo da entrega.
3. **Validar Integridade MVI:** Confirme `.oac.json` válido, cabeçalhos padronizados nas 5 primeiras linhas, links ativos em `navigation.md`, caminhos reais em `Codebase References` e todos os documentos estritamente `< 200` linhas.

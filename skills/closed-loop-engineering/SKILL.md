---
name: closed-loop-engineering
description: >-
  Manual operacional completo de Engenharia em Loop Fechado: Tríade specs/ (Proposal,
  Behaviour Spec, Tech Spec), docs/ARCHITECTURE.md acessível, instrumento de voo único
  (tools/dev.py check e doctor com test_manual_sync), 4 perguntas anti-procrastinação,
  Lotes de Confiança e blindagem anti-reward-hacking multi-stack.
---

# Engenharia em Loop Fechado

Este manual rege a criação de especificações verificáveis, papéis arquiteturais estritos, instrumento de voo único e revisão de contexto limpo (`spec-reviewer`) para impedir extrapolação silenciosa e deriva arquitetural.

---

## 1. Controle de Extrapolação: Os 5 Movimentos Antes do Código
1. **Declarar Condições e Motivos Antes da Arquitetura:** Liste o que precisa ser verdadeiro no domínio e *por que* antes de propor classes, tabelas ou pacotes.
2. **Explicitar Alternativas `Rejected`:** Documente os caminhos descartados como `Rejected: <Abordagem> — <Motivo concreto>`.
3. **Expor o Plano Antes de Codificar:** Apresente etapas verificáveis e módulos afetados antes da edição.
4. **Reimprimir o Exemplo Concreto de Uso:** Sempre que uma decisão tocar em assinatura pública, API ou CLI, reimprima o snippet exato até aprovação humana.
5. **Travar Decisões com `**Decided**`:** Escolhas aprovadas são marcadas com `**Decided**` na Spec e não podem ser reabertas silenciosamente.

---

## 2. A Tríade de Documentos em `specs/`
1. **`Proposal` (`specs/NNNN-proposal.md`):** Contexto, condições `**Decided**`, não-objetivos e alternativas `Rejected`. Uma preocupação por arquivo; imutável após aceita (`Status: Accepted`).
2. **`Behaviour Spec` (`specs/NNNN-behaviour.md`):** Exemplo Concreto de Uso aprovado e cenários observáveis Given/When/Then mapeados `1-para-1` em testes automatizados.
3. **`Tech Spec` (`specs/NNNN-tech.md`):** Invariantes técnicas `**Decided**` e tabela de módulos com papéis estritos (`entity | value | policy | port | adapter | service | controller`), zero `utils`/`helpers` e teto `<= 250` linhas por módulo novo.

---

## 3. `docs/ARCHITECTURE.md` Vivo e Acessível
Deve conter obrigatoriamente:
1. Diagrama Mermaid de fluxo de dependências (`controllers -> services -> policies/entities/values & ports <- adapters`);
2. Seção imediatamente abaixo intitulada **"Descrição Textual da Arquitetura (Acessível para Leitor de Tela)"** em lista numerada;
3. Tabela **"Onde vive"** cobrindo 100% dos módulos de produção e scripts de `tools/`, validada automaticamente por `tools/dev.py check`.

---

## 4. Instrumento de Voo Único (`tools/dev.py doctor` e `check`)
1. **`doctor`:** Valida versão do runtime, dependências, ausência de artefatos indevidos e integridade relacional SQLite (`PRAGMA integrity_check == [('ok',)]` e `PRAGMA foreign_key_check == []`).
2. **`build --if-stale` (quando aplicável):** Compara `mtime` real das fontes contra artefatos empacotados (nunca apenas `exists()`).
3. **`check`:** Executa `doctor`, valida `Role:`, limite de 250 linhas, ausência de `utils`/`helpers`, higiene de comentários, sincronia de `docs/ARCHITECTURE.md`, auto-teste `test_manual_sync`, **Orçamento de Velocidade de Testes** (AST anti-`venv`/`sleep` + `--durations=5` dentro dos tetos) e 100% da suíte sem filtros parciais.

---

## 5. As 4 Perguntas Anti-Procrastinação (Ferramentas Internas)
Antes de interromper o produto para construir uma ferramenta própria, responda por escrito:
1. Dá para usar pronto?
2. É bloqueante (gargalo real comprovado) e não apenas "útil"?
3. O escopo do que fará e do que **não** fará está escrito antes de começar?
4. "Pronto" cabe em uma única frase objetiva antes do primeiro commit?

---

## 6. Calibragem de Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`)
- Inicie em domínios novos com `Lote = 2`;
- Ao detectar falha na revisão, caia imediatamente para `1 → 1` (duas entregas limpas consecutivas após reformar o gate que deixou o defeito passar);
- Expanda progressivamente (`3 → 4 → 9`) mantendo revisão adversarial (`spec-reviewer`) ao final de cada onda.

---

## 7. Propriedades, Contratos e Mutação AST
- Módulos matemáticos e políticas puras críticas devem incluir testes baseados em propriedades (`hypothesis` / `@given`, `RuleBasedStateMachine`) e contratos (`@icontract`);
- Valide sobrevivência zero de mutantes via ferramenta MCP `run_mutation_check` (ou `suite-cli mutation-check`).

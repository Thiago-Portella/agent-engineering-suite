---
name: closed-loop-engineering
description: >-
  Manual operacional completo de Engenharia em Loop Fechado: Tríade specs/ (Proposal,
  Behaviour Spec, Tech Spec), docs/ARCHITECTURE.md acessível, instrumento de voo único
  (tools/dev.py check e doctor com test_manual_sync), 4 perguntas anti-procrastinação,
  Lotes de Confiança e blindagem anti-reward-hacking multi-stack.
---

# Engenharia em Loop Fechado

Regula especificações verificáveis, papéis arquiteturais estritos, instrumento de voo único e revisão de contexto limpo (`spec-reviewer`) para impedir extrapolação silenciosa e deriva arquitetural.

## 1. Controle de Extrapolação: Os 5 Movimentos Antes do Código
1. **Condições e Motivos:** Liste o que precisa ser verdadeiro no domínio e *por que* antes de propor classes, tabelas ou pacotes.
2. **Alternativas `Rejected`:** Registre descartes como `Rejected: <Abordagem> — <Motivo concreto>`.
3. **Plano Explícito:** Exponha etapas verificáveis e módulos afetados antes da edição.
4. **Exemplo Concreto de Uso:** Reimprima o snippet exato sempre que uma decisão alterar assinatura pública, API ou CLI até aprovação humana.
5. **Trava `**Decided**`:** Escolhas aprovadas recebem `**Decided**` na Spec e não podem ser reabertas silenciosamente.

## 2. Tríade de Documentos em `specs/`
1. **`Proposal` (`specs/NNNN-proposal.md`):** Contexto, condições `**Decided**`, não-objetivos e alternativas `Rejected`; imutável após `Status: Accepted`.
2. **`Behaviour Spec` (`specs/NNNN-behaviour.md`):** Exemplo Concreto de Uso e cenários Given/When/Then mapeados `1-para-1` em testes automatizados.
3. **`Tech Spec` (`specs/NNNN-tech.md`):** Invariantes `**Decided**` e tabela de módulos com papéis estritos (`entity | value | policy | port | adapter | service | controller`), zero `utils`/`helpers` e teto `<= 250` linhas por módulo novo.

## 3. `docs/ARCHITECTURE.md` Vivo e Acessível
Deve conter obrigatoriamente:
1. Diagrama Mermaid de fluxo de dependências (`controllers -> services -> policies/entities/values & ports <- adapters`);
2. Seção imediatamente abaixo intitulada **"Descrição Textual da Arquitetura (Acessível para Leitor de Tela)"** em lista numerada;
3. Tabela **"Onde vive"** cobrindo 100% dos módulos de produção e scripts de `tools/`, validada por `tools/dev.py check` junto com links Markdown relativos.

## 4. Instrumento de Voo Único (`tools/dev.py doctor` e `check`)
1. **`doctor`:** Valida versão do runtime, dependências, ausência de artefatos indevidos e integridade SQLite (`PRAGMA integrity_check == [('ok',)]` e `PRAGMA foreign_key_check == []`).
2. **`build --if-stale` (quando aplicável):** Compara `mtime` real das fontes contra artefatos empacotados (nunca apenas `exists()`).
3. **`check`:** Executa `doctor`, valida `Role:`, limite de 250 linhas, ausência de `utils`/`helpers`, higiene de comentários, sincronia de `docs/ARCHITECTURE.md`, links Markdown, `test_manual_sync`, **Orçamento de Velocidade de Testes** (AST anti-`venv`/`sleep` + `--durations=5`) e 100% da suíte sem filtros.

## 5. As 4 Perguntas Anti-Procrastinação (Ferramentas Internas)
Antes de interromper o produto para construir uma ferramenta própria, responda por escrito:
1. Dá para usar pronto?
2. É bloqueante (gargalo real comprovado) e não apenas "útil"?
3. O escopo do que fará e do que **não** fará está escrito antes de começar?
4. "Pronto" cabe em uma única frase objetiva antes do primeiro commit?

## 6. Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`), Propriedades e Mutação AST
- Inicie domínios novos em `Lote = 2`; em falha na revisão, caia para `1 → 1` após reformar o gate; expanda (`3 → 4 → 9`) mantendo revisão `spec-reviewer` ao fim de cada onda.
- Políticas puras críticas exigem testes de propriedades (`hypothesis`/`@given`, `RuleBasedStateMachine`), contratos (`@icontract`) e sobrevivência zero de mutantes via `run_mutation_check` (`suite-cli mutation-check`).

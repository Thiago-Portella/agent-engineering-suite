---
name: closed-loop-engineering
description: >-
  Manual operacional completo de Engenharia em Loop Fechado SQLite-first (.agents/project.db +
  .agents/project.sql), Rigor Crítico Matemático, instrumento de voo único (tools/dev.py check e
  doctor), 4 perguntas anti-procrastinação, Lotes de Confiança e blindagem anti-reward-hacking.
---

# Engenharia em Loop Fechado (SQLite-First & Rigor Crítico)

Regula especificações estruturadas verificáveis em `.agents/project.db` + `.agents/project.sql`, papéis arquiteturais estritos, instrumento de voo único e revisão adversarial (`spec-reviewer`) com **Rigor Crítico Matemático**.

## 1. Corte Limpo SQLite-First & Os 5 Movimentos Antes do Código
- **Fonte Única de Verdade:** Visão (`vision_items`), specs (`specs`), critérios (`acceptance_criteria`), decisões congeladas (`decisions`), catálogo de módulos (`modules`), lacunas (`reachability_gaps`), tarefas DAG (`tasks` / `task_dependencies`), notas (`knowledge_notes`) e revisões vivem em `.agents/project.db` (WAL no `.gitignore`) com dump determinístico `.agents/project.sql` versionado no Git. `README.md` é o único Markdown público (aposentando `specs/`, `docs/ARCHITECTURE.md`, `.agents/context/*.md` e `.tmp/tasks/`).
1. **Condições e Motivos:** Declare o que precisa ser verdadeiro no domínio e *por que* antes de propor classes ou tabelas.
2. **Alternativas `Rejected`:** Registre descartes em `rejected_alternatives` via `project_upsert_spec`.
3. **Plano Explícito:** Exponha etapas verificáveis, módulos com papéis estritos (`entity | value | policy | port | adapter | service | controller`), zero `utils`/`helpers` e teto `<= 250` linhas por módulo novo.
4. **Exemplo Concreto de Uso:** Reimprima o snippet exato sempre que uma decisão alterar assinatura pública, API ou CLI até aprovação humana.
5. **Trava `**Decided**`:** Escolhas aprovadas são gravadas via `project_record_decision(..., status="decided")` e são imutáveis sem `approved_by_human=true`.

## 2. Rigor Crítico Matemático (`spec-reviewer` & `Stop` Gate)
- **Critérios E2E Reais:** 100% dos critérios em `acceptance_criteria` de specs ativas devem atingir `verified_e2e` (ou `foundation_deferred` acompanhado de lacuna aberta em `reachability_gaps` exclusivamente quando `scope_kind='foundation_scope'`).
- **Zero Lacunas Bloqueantes & Sincronia de Módulos:** Exige 0 lacunas com `blocking=1` abertas e 100% dos módulos de produção em disco sincronizados na tabela `modules` (`project_sync_modules`).
- **Evidência Estruturada & Anti-Assinatura-Cruzada:** `spec-reviewer` audita o checklist adversarial de 10 pontos via `project_query` e só aprova com `actual_role == claimed_role` e `evidence` obrigatório (`reachability`, `orphans_checked=true`, `vision_alignment`, `e2e_evidence`).

## 3. Instrumento de Voo Único (`tools/dev.py doctor` e `check`)
1. **`doctor`:** Valida versão do runtime, dependências, ausência de artefatos indevidos e integridade SQLite (`PRAGMA integrity_check == [('ok',)]` e `PRAGMA foreign_key_check == []`).
2. **`build --if-stale` (quando aplicável):** Compara `mtime` real das fontes contra artefatos empacotados (nunca apenas `exists()`).
3. **`check`:** Executa `doctor`, valida `Role:`, limite de 250 linhas, ausência de `utils`/`helpers`, higiene de comentários, sincronia de módulos e links Markdown de `README.md`, `test_manual_sync`, **Orçamento de Velocidade de Testes** (AST anti-`venv`/`sleep` + `--durations=5`) e 100% da suíte sem filtros.

## 4. As 4 Perguntas Anti-Procrastinação (Ferramentas Internas)
Antes de interromper o produto para construir uma ferramenta própria, responda por escrito:
1. Dá para usar pronto?
2. É bloqueante (gargalo real comprovado) e não apenas "útil"?
3. O escopo do que fará e do que **não** fará está escrito antes de começar?
4. "Pronto" cabe em uma única frase objetiva antes do primeiro commit?

## 5. Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`), Propriedades e Mutação AST
- Inicie domínios novos em `Lote = 2`; em falha na revisão, caia para `1 → 1` após reformar o gate; expanda (`3 → 4 → 9`) mantendo revisão `spec-reviewer` + `security-reviewer` ao fim de cada onda.
- Políticas puras críticas exigem testes de propriedades (`hypothesis`/`@given`), contratos (`@icontract`) e sobrevivência zero de mutantes via `run_mutation_check` (`suite-cli mutation-check`).

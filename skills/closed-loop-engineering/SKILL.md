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
- **Fonte Única de Verdade (14 Tabelas Canônicas):** Visão (`vision_items`), specs (`specs`), vínculos de visão (`spec_vision_links`), critérios (`acceptance_criteria`), decisões congeladas (`decisions`), catálogo de módulos (`modules`), lacunas (`reachability_gaps`), tarefas DAG (`tasks` / `task_dependencies`), notas (`knowledge_notes`, com re-injeção ativa `[PROJECT-NOTES]` no `SessionStart`), revisões, verificações linha a linha (`review_verifications`) e telemetria determinística de bloqueios dos gates (`gate_telemetry`, exposta no `workspace_doctor`) vivem em `.agents/project.db` (WAL no `.gitignore`) com dump determinístico `.agents/project.sql` versionado no Git. `README.md` é o único Markdown público (aposentando `specs/`, `docs/ARCHITECTURE.md`, `.agents/context/*.md` e `.tmp/tasks/`).
1. **Condições e Motivos:** Declare o que precisa ser verdadeiro no domínio e *por que* antes de propor classes ou tabelas.
2. **Alternativas `Rejected`:** Registre descartes em `rejected_alternatives` via `project_upsert_spec`.
3. **Plano Explícito & Spec Coesa:** Exponha etapas verificáveis em **Spec coesa (`<= 8` critérios**, `domain_scope` único e `vision_item_ids` vinculados em `spec_vision_links`, salvo decisão humana), módulos com papéis estritos (`entity | value | policy | port | adapter | service | controller`), zero `utils`/`helpers` e teto **350L prod / 500L testes** (`<= 350` linhas produção, `<= 500` linhas testes).
4. **Exemplo Concreto de Uso:** Reimprima o snippet exato sempre que uma decisão alterar assinatura pública, API ou CLI até aprovação humana.
5. **Trava `**Decided**` & Escalonamento Fora de Silo:** Escolhas aprovadas são gravadas via `project_record_decision(..., status="decided")` e são imutáveis sem `approved_by_human=true`. Nunca reabra nem contorne uma decisão `**Decided**` dentro de uma subtarefa em silo; pare, apresente evidência ao humano e só persista alteração com `approved_by_human=true`.

## 2. Rigor Crítico Matemático (`spec-reviewer` Hostil Cego & `Stop` Gate)
- **Invocação Cega/Hostil no Fim da Entrega Macro:** Acione `spec-reviewer` e `security-reviewer` no fechamento de toda entrega macro passando apenas workspace e `spec_id` — é **proibido** enviar resumo otimista (*"tudo verde / confirme"*); o revisor audita do zero para tentar reprovar promessas sem consumidor, variáveis write-only, testes de flag interna e simplificações frente à visão. Todo achado não-corrigido imediatamente deve ser persistido em `reachability_gaps` ou `knowledge_notes` no `.agents/project.db`.
- **Critérios E2E Reais & Teto de 8 Critérios:** Specs ativas respeitam o teto de `<= 8` critérios (salvo decisão humana), com 100% dos critérios em `acceptance_criteria` atingindo `verified_e2e` (ou `foundation_deferred` com lacuna aberta em `reachability_gaps` exclusivamente quando `scope_kind='foundation_scope'`).
- **Tabela `review_verifications` com Validação Física no Disco:** Todo `APPROVED` exige `verifications=[...]` cobrindo 100% dos critérios (`kind='criterion'`), itens de `spec_vision_links` (`kind='vision'`) e promessas críticas (`kind='promise'`), com `writer_ref` (`arquivo:linha`), `consumer_ref` (`arquivo:linha` distinto), `test_ref` (teste de efeito observável) e `outcome` validados fisicamente no disco; citações inventadas, `writer_ref == consumer_ref` ou simplificações sem lacuna/decisão humana bloqueiam `APPROVED`.
- **Zero Lacunas Bloqueantes, Sincronia & Anti-Assinatura-Cruzada:** Exige 0 lacunas com `blocking=1` abertas, 100% dos módulos de produção sincronizados em `modules` (`project_sync_modules`), `actual_role == claimed_role` e `evidence` obrigatório (`reachability`, `orphans_checked=true`, `vision_alignment`, `e2e_evidence`).

## 3. Instrumento de Voo Único (`tools/dev.py doctor` e `check`)
1. **`doctor`:** Valida versão do runtime, dependências, ausência de artefatos indevidos e integridade SQLite (`PRAGMA integrity_check == [('ok',)]` e `PRAGMA foreign_key_check == []`).
2. **`build --if-stale` (quando aplicável):** Compara `mtime` real das fontes contra artefatos empacotados (nunca apenas `exists()`).
3. **`check`:** Executa `doctor`, valida `Role:`, limite **350L prod / 500L testes**, ausência de `utils`/`helpers`, higiene de comentários, **AST Anti-Mock / Anti-Shallow-Assert** (bloqueando tautologias, funções 100% rasas, over-mocking `>= 4` mocks e self-canceling SUT mocking), **cobertura AST real de imports**, sincronia de módulos e links Markdown de `README.md`, `test_manual_sync`, **Orçamento de Velocidade de Testes** (AST anti-`venv`/`sleep` + `--durations=5`) e 100% da suíte sem filtros.

## 4. As 4 Perguntas Anti-Procrastinação (Ferramentas Internas)
Antes de interromper o produto para construir uma ferramenta própria, responda por escrito:
1. Dá para usar pronto?
2. É bloqueante (gargalo real comprovado) e não apenas "útil"?
3. O escopo do que fará e do que **não** fará está escrito antes de começar?
4. "Pronto" cabe em uma única frase objetiva antes do primeiro commit?

## 5. Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`), Propriedades e Mutação AST
- Inicie domínios novos em `Lote = 2`; em falha na revisão, caia para `1 → 1` após reformar o gate; expanda (`3 → 4 → 9`) mantendo revisão `spec-reviewer` + `security-reviewer` ao fim de cada onda.
- Políticas puras críticas exigem testes de propriedades (`hypothesis`/`@given`) e contratos (`@icontract`); em `verify`/`run_mutation_check` (`suite-cli mutation-check`), os **6 papéis concretos** (`policy`/`value`/`entity`/`service`/`adapter`/`controller`) passam por **mutação AST diff-scoped** (`mutants_survived == 0`) e **`diff-coverage >= 80%`** sobre linhas executáveis alteradas.

## 6. Engenharia Defensiva (Ground Truth & Anti-Viés de Teste Verde)
- **Ground Truth Fail-Closed:** Proibido chutar constantes externas, protocolos, offsets ou formatos sem evidência comprovada (código, doc oficial ou captura real); na ausência de **Ground Truth**, falhe fechado e abra lacuna em `reachability_gaps`.
- **Anti-Viés de Teste Verde:** Nunca preserve um bug comprovado apenas para não quebrar um teste antigo/legado; corrija a causa raiz e alinhe o teste ao contrato real (escalonando ao humano se houver conflito com decisão `**Decided**`).
- **Persistência Obrigatória de Achados:** Qualquer defeito lateral ou lacuna descoberta em auditorias, depuração ou entregas macro que não seja corrigida na hora deve ser registrada imediatamente em `reachability_gaps` ou `knowledge_notes` no `.agents/project.db`.

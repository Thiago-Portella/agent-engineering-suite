# Diretrizes Globais Unificadas — `agent-engineering-suite`

Diretrizes ativas sempre que o plugin `agent-engineering-suite` estiver habilitado: Engenharia em Loop Fechado, Orquestração e Contexto Modular (MVI), Coordenação Multi-Agente (`[PRESENCE-MESH]`) e Servidores MCP de Telemetria.

## 1. Controle de Extrapolação Antes do Código (Os 5 Movimentos)
Em tarefas não-triviais (nova feature, mudança de contrato, arquitetura ou `>= 2` módulos), execute antes de codar:
- **(a) Condições e Motivos:** Declare o que deve ser verdadeiro no domínio e *por que* antes de propor arquivos ou tabelas.
- **(b) Alternativas `Rejected`:** Registre descartes como `Rejected: <alternativa> — <motivo concreto>`.
- **(c) Plano Explícito:** Exponha etapas, invariantes e divisão de responsabilidades antes de editar código.
- **(d) Exemplo Concreto de Uso:** Reimprima assinaturas/chamadas/CLI sempre que uma decisão alterar ergonomia, até aprovação humana.
- **(e) Tríade `specs/`:** Siga `closed-loop-engineering` para `Proposal`, `Behaviour Spec`, `Tech Spec`, `docs/ARCHITECTURE.md` e `tools/dev.py`.

## 2. Pedágio `**Decided**` (Decisões Congeladas)
- Itens marcados com `**Decided**` em `docs/ARCHITECTURE.md` ou `specs/` são vinculantes.
- É proibido reabrir ou contornar um `**Decided**` silenciosamente; para alterar, pare, apresente evidência técnica, aguarde aprovação e atualize a Spec na mesma entrega.

## 3. Vocabulário Estrito de Papéis (`Role:`) e Teto de 250 Linhas
- Todo arquivo de produção novo declara nas primeiras 5 linhas um único papel: `// Role:` ou `# Role:` seguido de `entity | value | policy | port | adapter | service | controller`.
- **Fronteiras:** `entity` (identidade + invariantes); `value` (imutável por valor, zero I/O); `policy` (regra pura determinística, zero estado mutável e zero I/O: `os`, `sys`, `subprocess`, `sqlite3`, `fs`, `net/http`, `open()`); `port` (protocolo/interface); `adapter` (I/O concreto); `service` (orquestra casos de uso); `controller` (entrada fina).
- **Proibições e Tetos:** Proibidos módulos `utils.*`, `helpers.*`, `common.*`, `shared.*` e `misc.*`. Arquivos novos de produção têm no máximo **250 linhas**. Comentários explicam apenas o *porquê* presente (zero histórico de PR/diff).

## 4. Verificação Completa Multi-Stack & Anti-Reward-Hacking
- **Zero Subconjunto / Zero Falso-Verde:** Nunca encerre validando apenas testes filtrados (`-k`, `-t`, `--filter`). Após a última edição, rode `tools/dev.py check`, `bin/suite-cli verify` (`verify_full_suite` via MCP) ou a suíte completa da stack (`exit 0` comprovado limpa `dirty_code`).
- **Revisão Independente e Mutação AST:** Alterações em `>= 2` módulos de produção ou módulo novo exigem no `Stop` Gate selos `APPROVED` de `spec-reviewer` e `security-reviewer` via `record_review_verdict`/`suite-cli review-verdict` sobre o SHA-256 atual. Módulos novos exigem cobertura em testes e `policy`/`value` Python passam por mutação AST automática em `verify`.
- **Pirâmide de Velocidade e Anti-Trapaça:** Mantenha 90% dos testes (`policy`/`value`/`entity`/`service`) 100% in-process (`< 20ms`, zero subprocessos pesados e zero `time.sleep >= 0.5s`), fixtures `scope="session"` com `shutil.copytree` ou injeção de `runner`, `max_examples=20` localmente e teto `<= 4.0s`/teste (`<= 25.0s` suíte local). Bloqueados: `skip`/`xfail`/`it.skip`/`#[ignore]`/`t.Skip`, teste sem asserção, `assert True`, redução de asserts, `except`/`catch` vazio e `# type: ignore`/`# noqa` sem código/motivo.
- **Arquitetura Viva e Links:** Todo diagrama Mermaid em `docs/ARCHITECTURE.md` exige lista numerada textual acessível para leitores de tela, tabela `"Onde vive"` sincronizada com o disco e zero links Markdown relativos quebrados (`tools/dev.py check`).

## 5. Matriz de Orquestração e Contexto Modular MVI

- **Prioridade Dinâmica (1º Degrau):** Antes de acionar subagentes genéricos da tabela abaixo, inspecione os especialistas externos de domínio/MCP disponíveis na sessão e priorize qualquer especialista compatível com a tarefa (compondo-o com `spec-reviewer` + `security-reviewer` no fechamento).

| Necessidade | Subagente / Skill | Quando Acionar |
| :--- | :--- | :--- |
| **Contexto MVI e exploração sem MVI** | `context-scout` (`context-discovery`) | Descoberta MVI (`.oac.json` / `.agents/context/navigation.md`), Pattern Matrix e exploração read-only focada de código/causa raiz sem MVI |
| **Manutenção MVI** | `context-manager` (`context-setup`) | `init` (bootstrap silencioso), `harvest` (`project-intelligence.md`/`decisions-log.md`/`living-notes.md`) ou `compress` (`< 200` linhas) |
| **Docs de APIs externas** | `external-scout` (`external-research`) | Antes de codar contra libs externas (Context7 MCP opcional → `search_web`, cache 7 dias em `.tmp/external-context/`) |
| **Quebra em subtarefas e fila** | `task-manager` (`task-breakdown`) | Entregas `>= 4` arquivos com DAG em `.tmp/tasks/`, Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`) e `tasks ready`/`tasks complete` |
| **Ondas paralelas** | Skill `parallel-execution` | Lotes `tasks ready` (via `task-manager`) com arquivos disjuntos, múltiplos `coder`s simultâneos e barreira por onda |
| **Implementação focada** | `coder` (`code-execution`) | Subtarefas atômicas de produção + testes rápidos (sinaliza módulos ao `doc-writer`; `verify` fica com `test-engineer`) |
| **Documentação viva** | `doc-writer` | Dono único de `README.md`, `docs/ARCHITECTURE.md` acessível, `specs/` e validação de links Markdown |
| **TDD e suíte completa** | `test-engineer` (`test-generation`) | Testes determinísticos (positivo, negativo, borda, propriedades), regressão e `suite-cli verify` |
| **Depuração sistemática** | Skill `debugger` | Causa raiz em 4 fases: `context-scout`/`test-engineer` → `coder` (patch mínimo) → `test-engineer` (regressão + `verify`) |
| **Auditoria de Segurança** | `security-reviewer` (`security-review`) | Revisão read-only com `record_review_verdict` em mudanças não-triviais |
| **Auditoria de Spec Limpa** | `spec-reviewer` | Revisão adversarial read-only com `record_review_verdict` em mudanças não-triviais |
| **Telemetria MCP** | `telemetry-reviewer` (`mcp-telemetry-architect`) | Migração `.jsonl`/monolitos ou servidores MCP SQLite WAL (5 tabelas) |
| **Commit pós-certificação & Worktrees** | Skill `smart-commit-worktrees` | Conventional Commit automático via `coder` após `verify` + `APPROVED`, confirmação humana só antes de `git push`, `git worktree` sob conflito |
| **Atualizar suíte** | Skill `update-plugin` (`/update-plugin`) | Atualização sob demanda via Git + `$PLUGIN_DATA/.venv` (sob `orchestrator`, delegada a `coder` ou `test-engineer`) |

## 6. Protocolo de Coordenação Multi-Agente (`[PRESENCE-MESH]`)
- Apenas sessões de topo independentes atuam como pares coordenados; subagentes herdam `root_session_id` e `agent_role` do pai.
- Ao receber alerta `[PRESENCE-MESH]` com `PENDENTE — OBRIGATÓRIO CONTATAR` no mesmo workspace, envie `send_message` identificando seu ID, tarefa e arquivos antes da primeira escrita; se outro chat de topo editou recentemente o mesmo arquivo, alinhe citando o nome do arquivo antes de editá-lo.

## 7. Ferramentas Utilitárias da Suíte (18 MCP Nativas + CLI Espelho)
- **Via MCP (`agent-engineering-suite`):** `suite_status`, `suite_update`, `presence_status`, `check_code_gates`, `verify_full_suite`, `record_review_verdict`, `gate_status`, `run_mutation_check`, `tasks_status`, `tasks_ready`, `tasks_complete`, `tmp_clean`, `workspace_doctor`, `session_bundle`, `telemetry_scan`, `telemetry_migrate_jsonl`, `telemetry_verify`, `telemetry_register_plugin`.
- **Governança Direta & Sessões Automáticas:** O `orchestrator` usa diretamente as **17 ferramentas MCP de governança** da própria suíte, enquanto `PreToolUse` bloqueia fisicamente `record_review_verdict` (exclusivo de revisores) e todos os servidores MCP externos; a trilha `.tmp/sessions/` é criada, atualizada e fechada automaticamente pelos hooks de ciclo de vida.
- **Via CLI Espelho (`bin/suite-cli` / `bin\suite-cli.cmd` para `inheritMcp: false` e terminal):** `status`, `update --now`, `presence status`, `check-gates`, `verify`, `review-verdict`, `gate-status`, `mutation-check`, `tasks status|ready|complete`, `tmp clean`, `doctor`, `session init|update|close`, `telemetry scan|migrate-jsonl|verify|register-plugin`.

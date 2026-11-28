# Diretrizes Globais Unificadas — `agent-engineering-suite`

Estas diretrizes estão ativas sempre que o plugin `agent-engineering-suite` estiver habilitado, consolidando Engenharia em Loop Fechado, Orquestração e Contexto Modular (MVI), Coordenação Multi-Agente (`[PRESENCE-MESH]`) e Arquitetura de Servidores MCP de Telemetria.

---

## 1. Controle de Extrapolação Antes do Código (Os 5 Movimentos)
Em tarefas não-triviais (novas funcionalidades, mudanças de contrato, arquitetura ou `>= 2` módulos), execute obrigatoriamente os 5 movimentos antes do código de produção:
- **(a) Condições e Motivos Antes da Arquitetura:** Declare explicitamente quais condições observáveis o sistema deve satisfazer e *por que* antes de propor classes, tabelas ou arquivos.
- **(b) Alternativas `Rejected`:** Liste as alternativas consideradas e a razão concreta do descarte (`Rejected: <alternativa> — <motivo concreto>`).
- **(c) Exposição do Plano Antes da Codificação:** Apresente a sequência de passos, invariantes e divisão de responsabilidades antes de editar código.
- **(d) Reimpressão do Exemplo Concreto de Uso:** Sempre que uma decisão alterar assinatura, chamada ou ergonomia de API/CLI/interface, reimprima o exemplo concreto de uso até aprovação humana.
- **(e) Tríade `specs/`:** Ao estruturar propostas (`Proposal`), cenários observáveis (`Behaviour Spec`), desenho interno (`Tech Spec`), `docs/ARCHITECTURE.md` ou `tools/dev.py`, carregue e siga a skill `closed-loop-engineering`.

## 2. Pedágio `**Decided**` (Decisões Congeladas)
- Qualquer item marcado com `**Decided**` em `docs/ARCHITECTURE.md` ou `specs/` é vinculante.
- É proibido reabrir, ignorar ou contornar silenciosamente um `**Decided**`. Para alterá-lo, pare a implementação, apresente a evidência técnica ao usuário, aguarde aprovação explícita e atualize a Spec na mesma entrega.

## 3. Vocabulário Estrito de Papéis (`Role:`) e Teto de 250 Linhas
- Todo arquivo de código de produção novo deve declarar nas primeiras 5 linhas seu papel arquitetural único:
  ```text
  // Role: entity | value | policy | port | adapter | service | controller
  # Role: entity | value | policy | port | adapter | service | controller
  ```
- **Fronteiras dos Papéis:**
  - `entity`: identidade contínua e mutação governada por invariantes.
  - `value`: dado imutável comparado por valor, zero I/O.
  - `policy`: cálculo/regra pura e determinística, zero estado mutável e zero I/O (`os`, `sys`, `subprocess`, `sqlite3`, `fs`, `net/http`, `open()`).
  - `port`: protocolo/interface abstrata na fronteira do domínio.
  - `adapter`: implementação concreta de I/O real (banco, disco, rede, UI, processos).
  - `service`: coordenador de casos de uso orquestrando `entities`, `values`, `policies` e `ports`.
  - `controller`: entrada fina (CLI, endpoint, hook, handler) que traduz entrada para um único comando de `service`.
- **Proibição de Gavetas Semânticas:** São proibidos módulos `utils.*`, `helpers.*`, `common.*`, `shared.*` ou `misc.*`.
- **Teto Estrito de Tamanho:** Arquivos novos de produção devem ter no máximo **250 linhas**.
- **Higiene de Comentários:** Explique apenas o *porquê* no estado presente; é proibido narrar histórico de PR/diff (`"antes era"`, `"mudou no commit"`).

## 4. Verificação Completa Multi-Stack & Anti-Reward-Hacking
- **Proibição de Sucesso por Subconjunto:** Nunca encerre declarando sucesso apenas com testes filtrados (`-k`, `-t`, `--filter`, arquivo isolado).
- **Comando Único / Suíte Completa (Zero Falso-Verde):** Execute `tools/dev.py check`, `bin/suite-cli verify` (ou `verify_full_suite` via MCP) ou a suíte completa da stack (`pytest`, `npm/pnpm/yarn/bun test`, `cargo test`, `go test ./...`, `dotnet test`) após a última edição. `dirty_code` só é limpo quando a execução termina com `exit 0` comprovado (`PostToolUse` sem erro ou `verify`), sem bypass por número de tentativas.
- **Gate Escalonado de Revisão Independente e Mutação Automática:** Alterações em `>= 2` módulos de produção ou criação de novo módulo exigem no `Stop` Gate selos `APPROVED` de `spec-reviewer` e `security-reviewer` registrados pelos próprios subagentes revisores (`suite-cli review-verdict` / `record_review_verdict`) sobre o digest SHA-256 atual dos arquivos. Novos módulos exigem referência em testes e módulos `policy`/`value` Python modificados passam por mutação AST incremental automática em `verify`.
- **Pirâmide de Velocidade e Orçamento de Testes:** Mantenha 90% dos testes (`policy`, `value`, `entity`, `service`) rodando **100% in-process** (`< 20ms`, zero subprocessos `git`/`python`/`npm` e zero `time.sleep >= 0.5s`). Use fixtures `scope="session"` com clonagem rápida (`shutil.copytree`) ou injeção de runner para adaptadores pesados (`venv`/`pip`), perfil rápido de propriedades (`max_examples=20` localmente) e orçamento físico em `tools/dev.py check` (`--durations=5`, teto `<= 4.0s` por teste e `<= 25.0s` na suíte local).
- **Anti-Trapaça (AST Guard Multi-Linguagem):** São bloqueados `skip`/`xfail`/`it.skip`/`#[ignore]`/`t.Skip`, testes sem asserção, `assert True` tautológico, redução de asserções existentes (Red-Green Lock), `except`/`catch` vazio e supressões (`# type: ignore`, `# noqa`) sem código e motivo.
- **Arquitetura Viva Acessível:** Todo diagrama Mermaid em `docs/ARCHITECTURE.md` deve ser acompanhado de uma lista numerada textual acessível para leitores de tela e da tabela `"Onde vive"` sincronizada com o disco (`test_manual_sync`).

## 5. Matriz de Orquestração e Contexto Modular MVI

| Necessidade | Subagente / Skill | Quando Acionar |
| :--- | :--- | :--- |
| **Contexto local MVI** | `context-scout` (`context-discovery`) | Sempre que o workspace tiver `.oac.json` ou `.agents/context/navigation.md` |
| **Setup de contexto MVI** | `context-manager` (`context-setup`) | Para extrair padrões reais do repositório em `.agents/context/` (`< 200` linhas) |
| **Docs de APIs externas** | `external-scout` (`external-research`) | Antes de codar contra bibliotecas externas sujeitas a mudanças (cache 7 dias em `.tmp/external-context/`) |
| **Quebra em subtarefas** | `task-manager` (`task-breakdown`) | Entregas tocando `>= 4` arquivos, respeitando Lotes de Confiança (`2 → 1 → 1 → 3 → 4 → 9`) |
| **TDD e suíte completa** | `test-engineer` (`test-generation`) | Autoria de testes determinísticos (positivos, negativos, borda e propriedades) e `suite-cli verify` |
| **Implementação focada** | `coder` (`code-execution`) | Execução de subtarefas atômicas (e todas as edições quando no agente principal `orchestrator`) |
| **Depuração sistemática** | Skill `debugger` | Investigação obrigatória de causa raiz em 4 fases antes de qualquer patch |
| **Auditoria de Segurança** | `security-reviewer` (`security-review`) | Revisão somente-leitura com emissão obrigatória de `review-verdict` em mudanças não-triviais |
| **Auditoria de Spec Limpa** | `spec-reviewer` | Revisão adversarial somente-leitura com emissão obrigatória de `review-verdict` em mudanças não-triviais |
| **Arquitetura de Telemetria MCP** | `telemetry-reviewer` (`mcp-telemetry-architect`) | Migração de logs `.jsonl`/monolitos ou criação de servidores MCP com SQLite WAL 5 tabelas |
| **Atualização sob demanda da suíte** | Skill `update-plugin` (`/update-plugin`) | Quando o usuário pedir para atualizar o plugin ou digitar `/update-plugin` |

## 6. Protocolo de Coordenação Multi-Agente (`[PRESENCE-MESH]`)
- Apenas sessões de topo independentes atuam como pares coordenados; subagentes herdam automaticamente a árvore da sessão pai (`root_session_id`) e seu `agent_role`.
- Ao receber alerta `[PRESENCE-MESH]` com `PENDENTE — OBRIGATÓRIO CONTATAR` no mesmo workspace, envie `send_message(Recipient="<ID_DO_PAR>", Message="Olá! Meu ID é <SEU_ID>. Estou trabalhando em <TAREFA> e pretendo modificar <ARQUIVOS>.")` antes da primeira escrita.
- Se outro chat de topo modificou recentemente o mesmo arquivo no mesmo diretório, alinhe via `send_message` citando o nome do arquivo antes de editá-lo.

## 7. Ferramentas Utilitárias da Suíte (MCP Nativo + CLI Espelho)
- **Via Servidor MCP (`agent-engineering-suite`):** `suite_status`, `suite_update`, `presence_status`, `check_code_gates`, `verify_full_suite`, `record_review_verdict`, `gate_status`, `run_mutation_check`, `telemetry_scan`, `telemetry_migrate_jsonl`, `telemetry_verify`, `telemetry_register_plugin`.
- **Via CLI Espelho (para subagentes `inheritMcp: false` e terminal):** execute `bin/suite-cli` (ou `bin\suite-cli.cmd` no Windows) a partir do diretório do plugin com os subcomandos equivalentes (`status`, `update --now`, `presence status`, `check-gates`, `verify`, `review-verdict`, `gate-status`, `mutation-check`, `telemetry scan|migrate-jsonl|verify|register-plugin`).

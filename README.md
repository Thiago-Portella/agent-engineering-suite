# Agent Engineering Suite (`agent-engineering-suite`)

Suíte generalista unificada e multiplataforma (Windows, Linux e macOS) para engenharia assistida por agentes no Antigravity, consolidando em um único pacote versionado:

- **Engenharia em Loop Fechado:** Os 5 Movimentos antes do código, decisões congeladas (`**Decided**`), vocabulário estrito de papéis de módulo (`Role:`), limite de 250 linhas para arquivos novos, `docs/ARCHITECTURE.md` acessível e instrumento de voo único (`tools/dev.py check`, incluindo validador automático de links Markdown).
- **Contexto Modular MVI, Pesquisa Externa & Orquestração:** Bootstrap silencioso do núcleo *Project Intelligence* (`navigation.md`, `project-intelligence.md`, `decisions-log.md`, `living-notes.md`), evolução (`harvest`) e compactação (`compress` `< 200` linhas) via `context-manager`, modo *Pattern Matrix* no `context-scout`, pesquisa externa via `external-scout` (Context7 opcional + fallback `search_web` em cache 7 dias), além de **11 agentes especialistas** (incluindo `doc-writer`) e **15 skills** (incluindo `parallel-execution`, `update-plugin` e `smart-commit-worktrees`).
- **Execução Paralela em Ondas, Trilha de Sessões & Diagnóstico:** Descoberta determinística de ondas prontas com disjunção estrita de arquivos via DAG `depends_on` (`tasks_status`, `tasks_ready`, `tasks_complete`), diagnóstico integrado do workspace (`workspace_doctor`), trilha auditável universal de sessões (`session_bundle` em `.tmp/sessions/` com ciclo *lazy* automático via hooks), limpeza segura de artefatos temporários (`tmp_clean`) protegendo tarefas e sessões `active` e fechamento com Conventional Commit pós-certificação (`smart-commit-worktrees`).
- **Governança de Orquestração & Guardrails Inteligentes (Spec 0009):** Acesso MCP direto no `orchestrator` limitado por allowlist física a **17/18 ferramentas** da suíte (bloqueando `record_review_verdict` e MCPs externos sem afetar sessões livres), ciclo *lazy* automático de `.tmp/sessions/` pelos hooks, guardrail único de MVI e lembrete não-bloqueante de commit no `Stop` Gate.
- **Coordenação Multi-Agente (`[PRESENCE-MESH]`):** Prevenção determinística de colisão de arquivos entre sessões paralelas de topo em SQLite WAL.
- **Zero-Bug Gates Multi-Stack (Zero Falso-Verde):** AST Guard nativo em Python e inspeção multi-linguagem (`TypeScript/JavaScript`, `Rust`, `Go`, `C#`), validação pós-execução via `PostToolUse` sem válvula de escape, mutação AST incremental automática em políticas puras e acoplamento criptográfico SHA-256 exigindo revisão independente (`spec-reviewer` + `security-reviewer`) em mudanças não-triviais.
- **Arquiteto de Telemetria MCP:** Radiografia automática, migração `.jsonl` -> SQLite WAL (5 tabelas + 4 índices) e revisão supervisionada por Duplo Gatilho.
- **Runtime Isolado, Auto-Reparo & Invisibilidade Total:** `.venv` gerenciada e auto-reparável (`ensurepip`) fora do repositório (`$PLUGIN_DATA/.venv`), subprocessos 100% silenciosos no Windows (`CREATE_NO_WINDOW` + `SW_HIDE`, zero janela visível) e atualização em background a cada 24h via `git fetch` + `git pull --ff-only`.

---

## Pré-requisitos
- **Python 3.11+** (`python3` ou `python` no `PATH`)
- **Git** instalado no `PATH`

---

## Instalação em 1 Comando

### Linux / macOS
```bash
git clone https://github.com/Thiago-Portella/agent-engineering-suite.git ~/.gemini/config/plugins/agent-engineering-suite
```

### Windows (PowerShell)
```powershell
git clone https://github.com/Thiago-Portella/agent-engineering-suite.git "$HOME\.gemini\config\plugins\agent-engineering-suite"
```

No primeiro `SessionStart`, o plugin cria automaticamente seu ambiente virtual isolado em `$PLUGIN_DATA/.venv` (com `mcp`, `tree-sitter-language-pack`, `ruff`, `hypothesis` e `icontract`) sem sujar a árvore Git local e passa a verificar atualizações silenciosamente a cada 24 horas.

---

## Componentes Incluídos

### 11 Agents (`agents/`)
`orchestrator`, `coder`, `test-engineer`, `doc-writer`, `context-scout`, `context-manager`, `external-scout`, `task-manager`, `security-reviewer`, `spec-reviewer`, `telemetry-reviewer`.

### 15 Skills (`skills/`)
`closed-loop-engineering`, `mcp-telemetry-architect`, `github-init`, `github-release-self-updater`, `context-discovery`, `context-setup`, `external-research`, `task-breakdown`, `parallel-execution`, `test-generation`, `code-execution`, `debugger`, `security-review`, `update-plugin`, `smart-commit-worktrees`.

### 18 Ferramentas MCP (`agent-engineering-suite`) & CLI Espelho (`bin/suite-cli`)
- `suite_status` / `bin/suite-cli status`
- `suite_update` / `bin/suite-cli update --now`
- `presence_status` / `bin/suite-cli presence status --workspace .`
- `check_code_gates` / `bin/suite-cli check-gates --file-path <arquivo>`
- `verify_full_suite` / `bin/suite-cli verify --workspace . --conv-id <id>`
- `record_review_verdict` / `bin/suite-cli review-verdict --workspace . --conv-id <sub_id> --reviewer-role <spec-reviewer|security-reviewer> --verdict APPROVED --summary "..."`
- `gate_status` / `bin/suite-cli gate-status --workspace . --conv-id <id>`
- `run_mutation_check` / `bin/suite-cli mutation-check --target-file <arquivo> --test-command "<cmd>"`
- `telemetry_scan`, `telemetry_migrate_jsonl`, `telemetry_verify`, `telemetry_register_plugin` / `bin/suite-cli telemetry scan|migrate-jsonl|verify|register-plugin`
- `tasks_status` / `bin/suite-cli tasks status --workspace . --feature <slug>`
- `tasks_ready` / `bin/suite-cli tasks ready --workspace . --feature <slug> --max-parallel 4`
- `tasks_complete` / `bin/suite-cli tasks complete --workspace . --feature <slug> --subtask <id> --summary "..."`
- `tmp_clean` / `bin/suite-cli tmp clean --workspace . [--external-days 7] [--task-days 30] [--session-days 7] [--dry-run]`
- `workspace_doctor` / `bin/suite-cli doctor --workspace .`
- `session_bundle` / `bin/suite-cli session init|update|close --workspace . --session-id <id>`

---

## Desenvolvimento e Verificação Completa

```bash
python tools/dev.py doctor
python tools/dev.py check
```

---

## Licença
Distribuído sob a licença [MIT](LICENSE).

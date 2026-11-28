# Agent Engineering Suite (`agent-engineering-suite`)

Suíte generalista unificada e multiplataforma (Windows, Linux e macOS) para engenharia assistida por agentes no Antigravity, consolidando em um único pacote versionado:

- **Engenharia em Loop Fechado:** Os 5 Movimentos antes do código, decisões congeladas (`**Decided**`), vocabulário estrito de papéis de módulo (`Role:`), limite de 250 linhas para arquivos novos, `docs/ARCHITECTURE.md` acessível e instrumento de voo único (`tools/dev.py check`).
- **Contexto Modular MVI & Orquestração:** Descoberta e extração de padrões locais em `.agents/context/` (`< 200` linhas por documento) + 10 agentes especialistas e 12 skills com nomes limpos.
- **Coordenação Multi-Agente (`[PRESENCE-MESH]`):** Prevenção determinística de colisão de arquivos entre sessões paralelas de topo em SQLite WAL.
- **Zero-Bug Gates Multi-Stack:** AST Guard nativo em Python e inspeção multi-linguagem (`TypeScript/JavaScript`, `Rust`, `Go`, `C#`), além de Gate `Stop` que reconhece a suíte completa de cada stack (`pytest`, `npm/pnpm/yarn/bun test`, `cargo test`, `go test ./...`, `dotnet test`).
- **Arquiteto de Telemetria MCP:** Radiografia automática, migração `.jsonl` -> SQLite WAL (5 tabelas + 4 índices) e revisão supervisionada por Duplo Gatilho.
- **Runtime Isolado + Auto-Update Silencioso:** `.venv` gerenciada fora do repositório (`$PLUGIN_DATA/.venv`) e atualização silenciosa em background a cada 24h via `git fetch` + `git pull --ff-only`.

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

### 10 Agents (`agents/`)
`orchestrator`, `coder`, `test-engineer`, `context-scout`, `context-manager`, `external-scout`, `task-manager`, `security-reviewer`, `spec-reviewer`, `telemetry-reviewer`.

### 12 Skills (`skills/`)
`closed-loop-engineering`, `mcp-telemetry-architect`, `github-init`, `github-release-self-updater`, `context-discovery`, `context-setup`, `external-research`, `task-breakdown`, `test-generation`, `code-execution`, `debugger`, `security-review`.

### Servidor MCP (`agent-engineering-suite`) & CLI Espelho (`bin/suite-cli`)
- `suite_status` / `bin/suite-cli status`
- `suite_update` / `bin/suite-cli update --now`
- `presence_status` / `bin/suite-cli presence status --workspace .`
- `check_code_gates` / `bin/suite-cli check-gates --file-path <arquivo>`
- `run_mutation_check` / `bin/suite-cli mutation-check --target-file <arquivo> --test-command "<cmd>"`
- `telemetry_scan`, `telemetry_migrate_jsonl`, `telemetry_verify`, `telemetry_register_plugin`

---

## Desenvolvimento e Verificação Completa

```bash
python tools/dev.py doctor
python tools/dev.py check
```

---

## Licença
Distribuído sob a licença [MIT](LICENSE).

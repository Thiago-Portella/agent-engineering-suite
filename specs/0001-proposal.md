# Proposal 0001: Unificação Generalista no Plugin `agent-engineering-suite`

- **Status:** Accepted
- **Data:** 2026-11-28

## 1. Contexto e Problema (Por quê)
As capacidades generalistas de engenharia assistida por agentes estavam fragmentadas em múltiplos diretórios globais independentes (`closed-loop-engineering`, `oac-context-kit`, `agent-presence-mesh`, `mcp-telemetry-architect` e skills avulsas), contendo caminhos fixos de máquina local, múltiplos processos concorrentes em `hooks.json`, verificadores restritos a uma única linguagem no `Stop` e ausência de mecanismo automático de sincronização e compartilhamento multiplataforma via GitHub.

## 2. Condições de Sucesso
- **Decided:** Nome único do plugin e repositório público: `agent-engineering-suite` (`https://github.com/Thiago-Portella/agent-engineering-suite`).
- **Decided:** Escopo unificado restrito às capacidades generalistas puras (Loop Fechado, Contexto MVI e Subagentes Especialistas, Malha de Presença Multi-Agente, Arquiteto de Telemetria MCP e Skills de GitHub/Auto-Update).
- **Decided:** Pacote 100% monolítico sempre ativo quando habilitado no host, sem toggles de subsistemas internos.
- **Decided:** Regras, skills e agents redigidos em `pt-BR`, com exemplos e perfis generalizados (`CLI`, `Desktop GUI`, `Backend/API`, `Web`, `Realtime/Game`) e sem imposição global de idioma sobre o bloco interno `thinking`.
- **Decided:** Vocabulário limpo para os 10 agents e 12 skills, removendo o prefixo legado `oac-`.
- **Decided:** Árvore do repositório Git mantida permanentemente limpa: `.venv`, bancos SQLite, estados de sessão e logs residem exclusivamente em `$PLUGIN_DATA` (ou diretório de dados do usuário fora do clone).
- **Decided:** Ambiente virtual próprio em `$PLUGIN_DATA/.venv` provisionado/atualizado em background por hash de `requirements.txt` contendo `mcp`, `tree-sitter-language-pack`, `ruff`, `hypothesis` e `icontract`, com fallback gracioso para Python `stdlib` enquanto o provisionamento inicial ocorre.
- **Decided:** Auto-update silencioso em background no `SessionStart` a cada 24h via `git fetch` + `git pull --ff-only`, sem injetar avisos no chat (registrando apenas em `$PLUGIN_DATA/logs/updater.log`).
- **Decided:** Dupla superfície simétrica de ferramentas utilitárias: servidor MCP nativo (`mcp_config.json`) e CLI espelho (`bin/suite-cli`) para subagentes com `inheritMcp: false`.
- **Decided:** Gate `Stop` e AST Guard multi-stack cobrindo Python (`ast` nativo) e linguagens populares via `tree-sitter` (`TypeScript/JavaScript`, `Rust`, `Go`, `C#`), reconhecendo suítes completas por stack (`tools/dev.py check`, `pytest`, `npm/pnpm/yarn/bun test`, `cargo test`, `go test ./...`, `dotnet test`).

## 3. Não-Objetivos (Out of Scope)
- Empacotar ferramentas dependentes de hardware local, drivers de áudio, leitores de tela específicos do Windows ou instâncias locais do Ollama (`local-llm-harness`, `screen-readers-mcp`, `agy-thinking-translator`, `nvgt-audiogame-expert`, `motor-rpg-telemetry`, `sound-intelligence`, `roland-v31-designer`).

## 4. Alternativas Rejeitadas (`Rejected`)
- **Rejected:** Embutir plugins dependentes de hardware/OS no mesmo pacote — quebraria a portabilidade imediata em Windows, Linux e macOS.
- **Rejected:** Executar `git pull` ou instalação de pacotes de forma síncrona bloqueante no `SessionStart` — degradaria o tempo de abertura da conversa e travaria sessões offline.
- **Rejected:** Armazenar `.venv` ou bancos SQLite dentro do diretório clonado do plugin — sujaria a árvore Git e impediria `git pull --ff-only` silencioso.
- **Rejected:** Expor utilitários apenas via MCP ou apenas via CLI — deixaria subagentes restritos sem ferramentas ou removeria chamadas tipadas do agente principal.
- **Rejected:** Manter verificação `Stop` restrita a `pytest` — bloquearia falsamente projetos em TypeScript, Rust, Go ou .NET.

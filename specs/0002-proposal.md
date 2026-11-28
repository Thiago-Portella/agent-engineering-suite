# Proposal 0002: Blindagem Integral Zero-Falso-Verde, Acoplamento Criptográfico de Agentes e Invisibilidade no Windows

- **Status:** Accepted
- **Data:** 2026-11-28

## 1. Contexto e Problema (Por quê)
Uma auditoria crítica profunda sobre a versão `1.0.0` do `agent-engineering-suite` identificou sete classes reais de defeitos operacionais e brechas de acoplamento entre agentes:
1. **Falso-Verde de Testes e Válvula de Escape:** `dirty_code` era limpo no `PreToolUse` antes mesmo da execução terminar e sem verificar se o comando passou (`exit 0`), além de um contador `retry_count < 3` que liberava o encerramento na 4ª tentativa mesmo com testes falhando.
2. **Desconexão de Estado e Corrida entre Coordenador e Subagentes:** O estado de verificação em arquivo plano `verification_state.json` sofria sobrescrita concorrente em subagentes paralelos e isolava `conversationId` individualmente, impedindo que `test-engineer` destravasse `orchestrator`.
3. **Ausência de Acoplamento Físico de Revisão e Isolamento Read-Only:** Revisões independentes (`spec-reviewer` e `security-reviewer`) existiam apenas em texto de prompt; `spec-reviewer` possuía `run_command` e `invoke_subagent` irrestritos; e agentes como `context-scout`, `security-reviewer` e `telemetry-reviewer` declaravam ferramentas ausentes no runtime (`list_dir`, `grep_search`, falta de `call_mcp_tool`).
4. **Testes Superficiais e Bug de Diretório na Mutação AST:** `execute_mutation_trial` executava o comando de teste com `cwd=target_path.parent` em vez da raiz do repositório, quebrando imports de pacotes `src/`, e nada obrigava cobertura de novos módulos nem mutação automática em módulos puros tocados.
5. **Corrupção Permanente de `.venv` Sem `pip` e Stub `WindowsApps`:** Uma interrupção prévia deixou `$PLUGIN_DATA/.venv` sem o módulo `pip` (`No module named pip`), desativando `tree-sitter` permanentemente sem auto-reparo, enquanto sugestões e scripts podiam acionar o atalho falso `WindowsApps\python.exe`.
6. **Contorno via Escrita em Shell:** Modificações de arquivos de código realizadas dentro de `run_command` passavam sem marcar `dirty_code` nem validar Gate U7/AST.
7. **Abertura Indevida de Janela de Terminal no Windows:** No `SessionStart`, o uso conflitante da flag Win32 `DETACHED_PROCESS` somado a subprocessos filhos (`pip`, `git`, `venv`) sem `CREATE_NO_WINDOW` + `SW_HIDE` e saltos `sh -> cmd.exe` fazia uma janela preta de console piscar/abrir na tela do usuário.

## 2. Condições de Sucesso (`**Decided**`)
- **Decided:** Substituir `verification_state.json` por tabelas transacionais SQLite WAL em `$PLUGIN_DATA/presence_mesh.db` indexadas por `root_session_id` (`verification_trees`, `subagent_spawns` tipados com `agent_role` e `review_verdicts`), eliminando condições de corrida e sincronizando `orchestrator` e subagentes.
- **Decided:** Jamais limpar `dirty_code` no `PreToolUse`. A limpeza exige comprovação pós-execução via `PostToolUse` sem `"error"` em comando de suíte completa ou execução direta de `suite-cli verify` / `verify_full_suite` com `exit 0`, sem qualquer válvula de escape por número de tentativas no `Stop` Gate.
- **Decided:** Gate Escalonado por Impacto no `Stop`: mudanças triviais (1 arquivo existente) exigem suíte completa `exit 0`; mudanças não-triviais (`>= 2` arquivos de produção tocados na árvore ou criação de novo módulo de produção) exigem também selos `APPROVED` de `spec-reviewer` e `security-reviewer` emitidos por subagentes reais (`conv_id != root_session_id`) atrelados ao digest SHA-256 exato dos arquivos atuais no disco.
- **Decided:** Isolamento físico Read-Only no `PreToolUse`: sessões cujo `agent_role` seja `spec-reviewer`, `security-reviewer` ou `context-scout` têm bloqueio imediato (`deny`) para ferramentas de escrita, invocação de subagentes mutáveis e comandos de terminal fora da lista estrita de inspeção somente-leitura.
- **Decided:** Rigor automático contra testes fracos em `verify_full_suite` / `suite-cli verify`: executa na raiz real do repositório (`repo_root`), exige que todo módulo novo de produção seja referenciado em arquivos de teste e roda mutação AST incremental automática nos módulos Python `Role: policy` e `Role: value` tocados na sessão, reprovando se qualquer mutante sobreviver.
- **Decided:** `PostToolUse` em `run_command` compara snapshots de arquivos de código modificados no workspace; se um comando de shell criou ou alterou código, marca `dirty_code = 1` na árvore da sessão e reporta eventuais violações Gate U7/AST.
- **Decided:** Auto-reparo integral de `$PLUGIN_DATA/.venv` (verificando `python -m pip --version`, executando `ensurepip --upgrade` ou recriando a `.venv` corrompida) e filtragem explícita contra stubs `WindowsApps\python.exe`.
- **Decided:** Política de Invisibilidade Total no Windows: proibido usar `DETACHED_PROCESS` em qualquer parte de `src/suite/`; 100% dos subprocessos (`Popen` e `run`) usam um adaptador centralizado com `CREATE_NO_WINDOW` + `STARTUPINFO(SW_HIDE)` (e `pythonw.exe` quando disponível para background), os scripts lançadores resolvem o binário Python real diretamente sem salto `sh -> cmd.exe` e sem tocar em `WindowsApps`, e `tools/dev.py` audita essa invariante via AST.

## 3. Não-Objetivos (Out of Scope)
- Alterar o escopo generalista do plugin ou adicionar dependências externas além das já previstas em `requirements.txt`.

## 4. Alternativas Rejeitadas (`Rejected`)
- **Rejected:** Manter `verification_state.json` com lockfile externo — não oferece integridade referencial nem consultas atômicas cruzadas com árvores de sessão e handshakes já presentes no SQLite WAL.
- **Rejected:** Manter limite `retry_count < 3` no `Stop` Gate — permite que o agente ignore falhas reais de testes apenas insistindo em encerrar 4 vezes.
- **Rejected:** Permitir que a própria sessão raiz (`conv_id == root_session_id`) registre `review-verdict` — permitiria auto-aprovação sem revisão independente de contexto limpo.
- **Rejected:** Combinar `DETACHED_PROCESS | CREATE_NO_WINDOW` no Windows — causa alocação visível de console nos subprocessos filhos (`pip`, `git`) e viola a experiência silenciosa do usuário.

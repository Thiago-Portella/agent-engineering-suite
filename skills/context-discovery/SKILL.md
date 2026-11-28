---
name: context-discovery
description: Descobre e carrega arquivos de contexto modular MVI (.agents/context, .oac.json e fallbacks) antes de iniciar uma implementação, ranqueados por prioridade (Critical, High, Medium).
---

# Context Discovery

Descobre convenções e padrões arquiteturais locais do repositório antes de planejar ou editar código, delegando ao subagente somente-leitura `context-scout`.

## Fluxo Operacional
1. **Invocar `context-scout`:** Chame `invoke_subagent(TypeName="context-scout", Role="Context Scout", Prompt=...)` pedindo para seguir [context-discovery-protocol.md](./context-discovery-protocol.md).
2. **Tratar `write_oac_json`:** Se retornar `source: none`, siga normalmente (ou ofereça `context-setup`). Se encontrar pasta válida sem `.oac.json`, registre `.oac.json` se autorizado.
3. **Carregar e Propagar:** Leia os arquivos `Critical` e `High` com `read_file` e repasse seus caminhos explicitamente aos subagentes `task-manager`, `test-engineer` e `coder`. Em caso de conflito com um `**Decided**` ou regra do `closed-loop-engineering`, prevalece o `closed-loop-engineering`.

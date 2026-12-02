---
name: context-discovery
description: Descobre e carrega arquivos de contexto modular MVI (.agents/context, .oac.json e fallbacks) ou conduz exploração read-only focada sem MVI via context-scout antes de planejar ou implementar.
---

# Context Discovery

Descobre convenções e padrões arquiteturais locais do repositório — ou realiza exploração somente-leitura focada sem MVI para mapear arquivos e causa raiz — delegando ao subagente read-only `context-scout`.

## Fluxo Operacional
1. **Invocar `context-scout`:** Chame `invoke_subagent(TypeName="context-scout", Role="Context Scout", Prompt=...)` pedindo para seguir [context-discovery-protocol.md](./context-discovery-protocol.md) no modo MVI e, quando não houver MVI ou o escopo exigir investigação de código/causa raiz, operar em modo de exploração read-only focada sem MVI.
2. **Tratar `write_oac_json` e Ausência de MVI:** Se retornar `source: none`, utilize o mapa de arquivos e evidências da exploração read-only retornada pelo `context-scout` (oferecendo `context-setup` apenas se fizer sentido). Se encontrar pasta válida sem `.oac.json`, registre `.oac.json` se autorizado.
3. **Carregar e Propagar:** Leia os arquivos `Critical` e `High` com `read_file` e repasse seus caminhos explicitamente aos subagentes `task-manager`, `test-engineer` e `coder`. Em caso de conflito com um `**Decided**` ou regra do `closed-loop-engineering`, prevalece o `closed-loop-engineering`.

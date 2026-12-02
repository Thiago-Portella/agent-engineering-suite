---
name: context-discovery
description: Descobre e carrega arquivos de contexto modular MVI (.agents/context, .oac.json e fallbacks), gera Pattern Matrix de módulos canônicos ou conduz exploração read-only focada sem MVI via context-scout antes de planejar ou implementar.
---

# Context Discovery

Descobre convenções e padrões arquiteturais locais do repositório, mapeia implementações canônicas (**Pattern Matrix**) antes da criação de módulos novos e realiza exploração somente-leitura focada sem MVI — delegando ao subagente read-only `context-scout`.

## Fluxo Operacional
1. **Invocar `context-scout`:** Chame `invoke_subagent(TypeName="context-scout", Role="Context Scout", Prompt=...)` pedindo para seguir [context-discovery-protocol.md](./context-discovery-protocol.md) no modo MVI; quando o escopo exigir investigação de código/causa raiz sem MVI, ativar exploração read-only focada; e, sempre que a entrega criar módulo novo, produzir o bloco **Pattern Matrix** (`2–3` implementações canônicas existentes com `caminho`, `papel` e `padrão a seguir`).
2. **Tratar Ausência de MVI e `write_oac_json`:** Se retornar `source: none`, utilize o mapa de arquivos e a *Pattern Matrix* retornados pelo `context-scout` e acione `context-manager` (`init` silencioso) quando o workspace ainda não tiver `.agents/context/`. Se encontrar pasta válida sem `.oac.json`, registre `.oac.json` se autorizado.
3. **Carregar e Propagar:** Leia os arquivos `Critical` e `High` com `read_file` e repasse seus caminhos e a *Pattern Matrix* explicitamente aos subagentes `task-manager`, `test-engineer` e `coder`. Se houver `ExternalScout Recommendation`, acione `external-scout`. Em conflito com um `**Decided**` ou regra do `closed-loop-engineering`, prevalece o `closed-loop-engineering`.

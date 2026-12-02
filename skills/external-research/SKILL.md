---
name: external-research
description: Pesquisa e faz cache local (7 dias em .tmp/external-context/ + .metadata.json) da documentação oficial de bibliotecas externas com suporte opcional a Context7 e fallback gracioso para search_web.
---

# External Research

Evita uso de APIs obsoletas delegando a pesquisa oficial (Context7 opcional → fallback `search_web`) e o cache local ao subagente `external-scout`.

## Fluxo Operacional
1. **Invocar `external-scout`:** Chame `invoke_subagent(TypeName="external-scout", Role="External Scout", Prompt=...)` informando pacote, tópico, versão alvo e caminho do workspace.
2. **Resolução Graciosa de Fonte:** O `external-scout` consulta cache local (`ttl_days: 7`); em cache miss, tenta documentação estruturada via Context7 se disponível e cai automaticamente para `search_web` quando ausente.
3. **Ler Cache Confirmado:** Leia `.tmp/external-context/<pacote>/<topico>.md` (e verifique `.metadata.json` com `package`, `topic`, `source`, `cached_at`, `ttl_days`, `urls`) via `read_file`, usando apenas assinaturas verificadas.
4. **Higiene de `.tmp/`:** Garanta `.tmp/` no `.gitignore` e limpe caches vencidos quando necessário via `bin/suite-cli tmp clean --workspace . --external-days 7 --task-days 30 --dry-run`.

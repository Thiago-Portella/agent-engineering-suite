---
name: github-release-self-updater
description: >-
  Receita arquitetural de custo zero e sem domínio próprio para implementar auto-atualização
  segura de aplicações desktop usando GitHub Release Assets (latest.json estático via CDN,
  validação SemVer/SHA-256/anti-Zip-Slip e script trampolim sem privilégios de administrador).
---

# Auto-Atualização Segura via GitHub Release Assets

Guia arquitetural para dotar aplicações portáteis/desktop de auto-atualização consumindo apenas assets estáticos do GitHub Releases.

## 1. Descoberta Estática Sem Rate-Limit
- Nunca consulte `api.github.com/repos/.../releases/latest` nos clientes finais (limite anônimo de 60 req/h por IP).
- Consulte sempre a URL estática de CDN: `https://github.com/<owner>/<repo>/releases/latest/download/latest.json`.

## 2. Contrato `latest.json` e Políticas Puras (`policy`)
- Campos obrigatórios: `version`, `tag`, `published_at`, `asset_name`, `download_url` (`https://`), `sha256` (64 hex) e `release_notes`.
- Compare SemVer numericamente `(major, minor, patch)`, valide `sha256` incrementalmente durante o streaming (apagando imediatamente arquivos parciais divergentes) e inspecione todas as entradas do `.zip` antes de extrair para bloquear Zip Slip (`..`, caminhos absolutos ou prefixos de unidade).

## 3. Proteção do Modo Desenvolvimento
- Bloqueie auto-aplicação binária quando a aplicação estiver rodando diretamente do código-fonte não empacotado (ex.: `not getattr(sys, "frozen", False)`), evitando sobrescrever repositórios Git de desenvolvimento.

## 4. Substituição Segura e UX Acessível
- Extraia em diretório temporário isolado e aplique via processo desacoplado após o término do `PID` atual, preservando dados e configurações do usuário na raiz e espelhando apenas diretórios internos de runtime (`_internal`).
- Em checagens automáticas de inicialização, rode em segundo plano e falhe em silêncio absoluto quando offline.

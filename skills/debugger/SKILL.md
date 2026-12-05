---
name: debugger
description: Depuração sistemática em 4 fases orientada a evidências para qualquer bug, falha de teste ou comportamento inesperado — proíbe chutes e exige causa raiz comprovada antes do patch.
---

# Systematic Debugger

> **Lei de Ferro:** Nenhuma correção de código pode ser escrita antes de comprovar a causa raiz na Fase 1 — e nenhum bug pode ser encerrado sem varrer seus caminhos irmãos e validar contratos cruzados.

## As 4 Fases Obrigatórias
1. **Investigação de Causa Raiz (e Checagem de Contrato):** Leia mensagens/tracebacks completos, reproduza de forma determinística, inspecione `git diff` recente e rastreie o dado inválido até sua origem. Antes de classificar um comportamento como bug, confira `specs/`, `.agents/context/decisions-log.md` e os testes existentes para não alterar contratos intencionais.
2. **Análise de Padrão e Fronteiras:** Compare a implementação defeituosa linha a linha com um caso funcional equivalente e verifique os contratos produtor → consumidor nas fronteiras entre módulos adjacentes.
3. **Hipótese Única e Experimento Mínimo:** Formule *"A causa raiz é X porque Y"* e valide com o menor teste possível; se falhar, descarte sem empilhar remendos.
4. **TDD + Dupla Reforma:** Escreva primeiro o teste que falha reproduzindo a causa raiz, aplique a correção cirúrgica, varra todos os caminhos irmãos, execute a suíte completa sem filtros (`exit 0`) e fortaleça o gate ou teste de propriedade que impeça toda a classe do defeito. Se 3 tentativas consecutivas falharem, pare e alinhe com o usuário.

## Protocolo Anti-Falso-Fim e Convergência Real
Em bases grandes, uma suíte "100% verde" cria falso conforto e esconde bugs nas lacunas entre testes. Aplique estas 4 travas em toda sessão de depuração:

1. **Caça Obrigatória a Caminhos Irmãos (*Sibling-Path Sweep*):**
   - Corrigiu uma causa raiz em um ponto? Nunca feche o bug ali. Varra todos os caminhos irmãos equivalentes na base antes de encerrar:
     - Ciclo de vida simétrico (`start`/`stop`, `open`/`close`, `acquire`/`release`, `undo`/`redo`).
     - Ramos paralelos de mesma regra (ex.: single-item vs. batch/multi-track, síncrono vs. assíncrono).
     - Outros diálogos, handlers de evento, rotas ou serviços que mutam ou leem a mesma entidade/estado.
2. **Auditoria de Contratos Cruzados (*Cross-Module Boundary Check*):**
   - Bugs de integração são invisíveis olhando um arquivo isolado. Inspecione explicitamente a fronteira produtor → consumidor:
     - Chaves, tipos e formatos de payload/dicionário produzidos vs. lidos pelo chamador.
     - Parâmetros de domínio propagados entre subsistemas (ex.: unidades, taxa de amostragem, encoding, fuso, flags de modo).
     - Troca de estado global/contexto/projeto enquanto workers, filas ou callbacks assíncronos estão em voo.
3. **Imunidade ao Falso Conforto de Testes Verdes + Respeito a Specs:**
   - Trate testes 100% verdes como piso mínimo, jamais como prova de ausência de bugs — busque ativamente lacunas de cobertura em caminhos secundários e bordas.
   - Em contrapartida, **nunca** trate comportamento estranho como defeito sem checar primeiro `specs/` (`**Decided**`), `decisions-log.md` e os testes existentes (ex.: busca flexível intencional, conexões read-only imutáveis ou fluxos previstos em Spec). Se houver conflito real entre Spec e código, reporte ao coordenador/usuário.
4. **Critério Objetivo de Convergência (*Zero-Bug Stop Condition*):**
   - Em pedidos amplos ("depurar até não sobrar bugs", auditoria completa de estabilidade), **jamais** declare conclusão por sensação ou após limpar apenas os subsistemas mais visíveis.
   - Só encerre quando cumprir **todas** as condições abaixo:
     1. Pelo menos **uma rodada final de varredura** cobrindo módulos secundários ainda não inspecionados + caminhos irmãos das correções recentes retornar **zero novos bugs comprovados**.
     2. Toda correção aplicada possuir teste de regressão determinístico cobrindo a causa raiz (sem `skip`, `xfail` ou relaxamento de asserções).
     3. A **suíte completa sem filtros** da stack passar com `exit 0` após a última edição.


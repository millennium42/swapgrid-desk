# Avanço 32 — S05: redução dinâmica do limite de exportação

**Base:** `main` público em `102618ea72364a4afcb0eef9888156a694738129`
**Branch de trabalho:** `codex/advance-32-s05-site-limit`
**Classificação:** fatia sintética local; S05 permanece parcial no inventário.

## Requisito → contrato → código

- **Requisito:** [spec Zyrelyx, §9, S05](../spec/SwapGrid-Desk-Spec-Zyrelyx.md#9-cenários-obrigatórios-e-aceitação) exige replanejar após falha de baia bidirecional, redução do limite ou quarentena, sem inserir despacho inválido no ledger.
- **Contrato:** `site.export_limit_reduced` é um evento persistido e idempotente. O valor deve ser finito, não negativo e menor ou igual ao limite corrente. Uma aplicação válida atualiza o snapshot; planos, conjuntos de candidatos e decisões vinculados à versão anterior deixam de ser utilizáveis. A decisão antiga é recusada antes de produzir ledger. O replanejamento usa o teto atual e o commit revalida esse mesmo teto.
- **Código:** [simulation.py](../../simulation.py) aplica a redução, rejeita aumentos e valida o despacho também durante preview/commit. [api.py](../../api.py) declara e allowlista o evento no worker de comandos persistidos, aplica o handler e expõe `site_export_kw` no snapshot. [App.tsx](../../apps/web/src/App.tsx) oferece o controle acessível por teclado, mostra o limite vigente e submete o comando idempotente; o resumo do evento aparece no trace.

## Teste → evidência

- [test_simulation.py](../../test_simulation.py) cobre a redução do limite, rejeição de aumentos/entradas inválidas, stale preview e commit replanejado sob o teto.
- [test_api.py](../../test_api.py) cobre persistência/idempotência, avanço de versão, invalidação dos registros antigos, rejeição da decisão anterior sem linha de ledger, rejeição de aumento e commit do novo plano dentro do teto.
- `rtk python -m unittest discover`: **155 testes passaram; 13 testes PostgreSQL ignorados** porque `SWAPGRID_TEST_DATABASE_URL` não estava configurado.
- `rtk npm test`: **39 passaram**. `rtk npm run lint`: **passou sem avisos**. `rtk npm run build`: **passou** (`tsc -b` e Vite).
- `rtk npm run test:e2e:advance32`: **passou** com Microsoft Edge 158, UI real, API e SQLite temporários em loopback, opt-in de providers desativado e zero chamadas a provider. O fluxo obteve uma decisão antiga de 1 kW, aplicou o teto 0,5 kW por formulário com Enter, confirmou retry idempotente, tentou a decisão obsoleta (rejeitada, ledger com zero linhas), replanejou com candidatos em 0 e 0,5 kW e comitou 0,5 kW. O foco de teclado ficou visível; não houve erro de página/console nem overflow horizontal em 1280×720 e 360×800.
- A tarifa de venda sintética de R$ 10/kWh (compra R$ 0,35/kWh) é uma fixture de estresse para tornar observável a cotação antiga de 1 kW; não representa tarifa, mercado ou resultado físico.

Evidência gerada pelo navegador: [JSON](advance32-s05-site-export-limit-evidence/evidence.json), [controle desktop 1280×720](advance32-s05-site-export-limit-evidence/s05-control-desktop-1280x720.png), [controle mobile 360×800](advance32-s05-site-export-limit-evidence/s05-control-mobile-360x800.png) e [commit mobile 360×800](advance32-s05-site-export-limit-evidence/s05-commit-mobile-360x800.png). O JSON registra hashes SHA-256 dos três screenshots, origens loopback observadas, estado do ledger, recibo e status do browser.

## Limites

- Este aceite comprova apenas a redução dinâmica do limite de exportação. Falha de baia, quarentena e combinações do S05 não foram reunidas em um cenário golden único; por isso o [inventário do avanço 29](advance-29-readiness-inventory.md) continua marcando S05 como parcial.
- A validação é local e sintética. Não implementa nem afirma modelo físico de baia, não altera a função objetivo do solver, não chama provider, não realiza transação real e não faz deploy.
- Os testes de integração PostgreSQL foram ignorados por falta de banco descartável configurado. O repositório não contém workflow CI versionado; nenhum status de CI é reivindicado.

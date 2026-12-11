# Avanço 31 — S03: reserva firme do Apêndice A

## Fonte e escopo

Este avanço cobre S03 da especificação (§9) e o recorte normativo do Apêndice A, itens 1–3. O anexo fornecido pelo usuário foi comparado à cópia versionada em `docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md`; as 194 linhas coincidem. O documento foi tratado como requisito de produto e cenário de teste. A autorização para implementar e enviar commits públicos vem do pedido direto do usuário; não há autorização para operações reais de bateria, publicação de serviço ou deployment.

O avanço acrescenta regressões da prévia de um passo, alocação da reserva, invalidação do plano antigo e resposta segura à falha do pack C. Inclui também um E2E de navegador com a interface, API e SQLite temporários. Não altera o solver MPC.

## Requisito → contrato → código → teste → evidência

| Requisito | Contrato observado | Código e regressão | Evidência |
| --- | --- | --- | --- |
| Antes do evento, a referência de um passo despacha B a 2 kW e C a 1 kW; A fica reservado. | 0,75 kWh AC, B termina em aproximadamente 4,044 kWh, C em 2,722 kWh e margem incremental de R$ 0,85; não entra linha no ledger só por pré-visualizar. | `test_api.ApiContractTest.test_s03_appendix_a_golden_reservation_commit_and_failed_c_replan`; `test_simulation.AppendixATest.test_reservation_replans_and_commits_once`. | O teste constrói `Simulation` com o snapshot lido da API e fixa os valores de referência do Apêndice A. Ledger continua vazio antes do commit. |
| Chega a reserva firme `swap-b` de família X, com prazo 17:15 e mínimo 4,25 kWh. | A reserva fica ligada ao pack B e excluída do despacho. O plano/decisão anterior fica obsoleto; o ledger continua vazio até novo plano e commit. | Mesma regressão API; evento `reservation.created`; tentativa de commit obsoleto rejeitada com `409 stale_decision`. | E2E: `swap-b → B`; consulta antiga retorna `ABSTAIN / STALE_PLAN`; zero linhas no ledger antes do replanejamento. |
| Depois de replanejar, C ainda pode vender no primeiro intervalo. | Um único commit no intervalo: C a 1 kW, 0,25 kWh exportados, margem R$ 0,283333; um evento `step.committed`. | Teste API verifica replanejamento, candidato e recibo; E2E executa a ação pela interface via teclado e relê API/trace. | Run `432e6f67-741a-4796-ae1a-8a38ee697883`; command `63edcd62-4257-4fa7-8b1f-0ebbe699db7a`; `candidate_set_hash=92d27452d28e1b14d0e730f162c9aca449df15a507c112cb752c216850d0689d`. |
| Se C falhar, exportação fica em zero e as reservas permanecem. | C indisponível; nova prévia sem descarga; próximo intervalo é HOLD sem importação/exportação; `swap-a → A` e `swap-b → B` permanecem. | Teste de simulação e teste API cobrem disponibilidade, viabilidade do serviço, reservas e ledger; E2E marca C indisponível, replaneja e comita HOLD. | E2E: segundo commit `59f55fd0-7422-4d6a-a772-e501b437c34e`; ledger final tem dois passos (uma venda, um HOLD) e exatamente dois eventos `step.committed`. `candidate_set_hash=2898a9613e44b4915024e05ff4bc17ed4f74fcec7631e9142277456cadd58a36`. |

### Referência de um passo e MPC da interface

O Apêndice A especifica um recorte de 15 minutos. A regressão de `Simulation.preview()` confere a ação exata B=2 kW + C=1 kW, 0,75 kWh e R$ 0,85. A interface/API usa MPC rolante de 32 intervalos (oito horas); no E2E, o candidato `ADJUSTED_MARGIN` antes da reserva já escolhe C=1 kW e margem R$ 0,283333. Após reservar B, a ação de primeiro intervalo continua em C=1 kW. Esses resultados têm horizontes distintos e são registrados separadamente; o resultado da prévia de um passo não é atribuído à resposta do MPC de 32 intervalos.

## E2E de interface e transporte

Execução final: `rtk npm --prefix apps/web run test:e2e:advance31`, Edge `158.0.4370.61`, run ID `432e6f67-741a-4796-ae1a-8a38ee697883`. O fluxo usou Vite, API em loopback, SQLite temporário e provedores externos desativados. A automação bloqueia pedidos fora de `127.0.0.1` e terminou com saída zero.

- Em 1280×720, `document` e `body` mediram 1280 px; em 360×800, ambos mediram 360 px. Nenhum dos dois viewports teve overflow horizontal.
- Correção tarifária, criação de reserva, indisponibilidade de C e replanejamento foram alcançados por Tab e ativados por Enter. Os alvos mediram foco visível com outline sólido de 3 px.
- A página e o console não reportaram erros. As duas origens observadas foram loopback nas portas temporárias 60667 e 60668.
- Após o processo, sondas TCP independentes confirmaram as duas portas fechadas. O script também encerra browser e serviços, verifica listeners e remove a pasta temporária do SQLite.

## Validação executada

- `rtk python -m unittest discover`: **153 passaram; 13 foram ignorados**, pois dependem de `SWAPGRID_TEST_DATABASE_URL` para um PostgreSQL descartável.
- `rtk npm --prefix apps/web test`: **39 passaram**.
- `rtk npm --prefix apps/web run lint`: passou.
- `rtk npm --prefix apps/web run build`: TypeScript e Vite passaram.
- `rtk npm --prefix apps/web run test:e2e:advance31`: passou no Edge com API/UI reais em loopback e evidência registrada.
- `rtk git diff --cached --check`: passou para os oito arquivos desta entrega, sem erros de whitespace.

## Limites

Os preços, packs e eventos são sintéticos; este teste não valida telemetria, tarifas de concessionária, desempenho de bateria física ou uma operação BSS real. O E2E cobre o fluxo S03 focal e dois commits, não a jornada de 24 horas. A bateria PostgreSQL não foi executada por falta de banco descartável. Nenhum serviço foi implantado.

## Artefatos E2E

- [Evidência estruturada](advance31-s03-e2e/browser-evidence.json)
- [Resultado desktop 1280×720](advance31-s03-e2e/result-desktop-1280x720.png)
- [Resultado móvel 360×800](advance31-s03-e2e/result-mobile-360x800.png)

SHA-256 dos artefatos da execução final:

| Arquivo | SHA-256 |
| --- | --- |
| `browser-evidence.json` | `694a1e4793afa1f61fe9cd146f15a633756f1e778ccf409be71c92e50c5e79a3` |
| `result-desktop-1280x720.png` | `5d1222a3f1af6f69978e24418d8d87de22dbfce7821c8cc155f3a1bd54ab6dba` |
| `result-mobile-360x800.png` | `e0935f1aa210a19a0799b2a45879d0d7462e17c3f31bf231e06ecfbe6c906cf6` |

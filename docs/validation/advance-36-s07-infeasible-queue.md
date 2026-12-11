# Avanço 36 — S07: fila firme inviável

**Base:** `88eb99a66472b740e38b4989268ebdd543bf9eb6` (Stage35, `origin/main` no início do avanço)
**Branch:** `codex/advance-36-s07-infeasible-queue`
**Classificação:** fatia sintética/local concluída; S07 permanece **PARCIAL**.

## Escopo

A especificação §9/S07 pede fallback explícito quando uma fila não pode ser atendida, sem exportação que agrave o serviço. Este avanço fecha o contrato da reserva firme atribuída que é fisicamente carregável até a capacidade nominal, mas não alcança a energia mínima no prazo. O teste cobre a integração API → plano → abstenção do Decisor → UI. Não altera o modelo físico, a função financeira ou o comportamento do HOLD manual.

## Fixture e contrato API

O teste `test_api.ApiContractTest.test_s07_infeasible_firm_reservation_abstains_without_side_effects` cria `swap-tight-deadline` para o pack C/família Y, com prazo 17:15 e requisito de 4,0 kWh. No fixture, C parte de 3,0 kWh, tem capacidade 4,0 kWh, carga máxima de 4 kW, eficiência 0,9 e intervalo de 15 minutos. Mesmo na carga máxima, o solver independente calcula aproximadamente 3,9 kWh no prazo, com déficit de 0,1 kWh.

A API aceita a reserva atribuída, retorna um plano sem exportação e o Decisor responde `ABSTAIN / ALL_CANDIDATES_INFEASIBLE`, sem `decision_id` ou `candidate_id`. O teste verifica que a tentativa não altera o snapshot, não avança o cursor, não emite quote, não grava comando de passo e não cria linha de ledger. O conjunto de candidatos e o evento de reserva permanecem registrados para auditoria. O primeiro passo projetado carrega C, mas a abstenção não autoriza essa ação.

## E2E no Edge

O harness `apps/web/e2e/advance36-s07-infeasible-queue.mjs` subiu UI e API temporárias em loopback com SQLite temporário e provedores desligados. O Edge `158.0.4370.61` criou o run, recebeu a reserva pela API e acionou “Advance one step” com Enter. A UI planejou, recebeu a abstenção e mostrou `ALL_CANDIDATES_INFEASIBLE`, “Every candidate fails the service feasibility gate” e “No export is approved”. Nenhum `POST /step` ocorreu; versão, cursor, packs, reservas e ledger ficaram inalterados depois da decisão. O SQLite contém um candidate set, zero decision quotes e zero comandos de passo.

Em 1280×720 e 360×800, `document` e `body` não tiveram overflow horizontal. Tab/Enter alcançou o botão de passo; o foco visível tinha outline sólido de 3 px nos dois viewports. As capturas foram inspecionadas após a execução.

## Validação

- `rtk python -m unittest discover -q`: **165 passaram; 13 PostgreSQL ignorados** porque `SWAPGRID_TEST_DATABASE_URL` não estava configurada para um banco descartável.
- `rtk npm --prefix apps/web test`: **39 passaram**.
- `rtk npm --prefix apps/web run lint`: passou sem avisos.
- `rtk npm --prefix apps/web run build`: TypeScript e Vite passaram.
- `rtk npm --prefix apps/web run test:e2e:advance36`: passou no Edge com UI/API/SQLite temporários; 0 chamadas a provider.
- A execução confirmou o fechamento das duas portas temporárias e a remoção do SQLite temporário.

## Evidências

- [Recibo E2E, estado, acessibilidade, viewports, limpeza e hashes](advance-36-s07-infeasible-queue-evidence/evidence.json) — SHA-256 `a32a6e344a442fe98536705e5b873dcfa2e695a8f912ac1505e2efbd3aaed1b8`.
- [ABSTAIN no desktop 1280×720](advance-36-s07-infeasible-queue-evidence/infeasible-queue-desktop-1280x720.png) — SHA-256 `fea064ec661a233b0924f1be0ceb80ea3cd7dc898f868c4913c2f418ee0c37c8`.
- [ABSTAIN no mobile 360×800](advance-36-s07-infeasible-queue-evidence/infeasible-queue-mobile-360x800.png) — SHA-256 `c43d4c752ad768ae0ab1e9cf8f1c1e602947f67cfb9e638c9f55496811e1b94b`.

## Limites

Os dados e resultados são sintéticos. Este aceite cobre o caminho MPC da UI e comprova que a abstenção não chama `/step`; não valida providers reais, sensores, ativos físicos, transações de operação ou a variante de queda do modelo. S07 permanece parcial pelas variantes não cobertas. O HOLD manual permanece fora deste E2E e não foi alterado.

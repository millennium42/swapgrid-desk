# Avanço 30 — S08: tarifas negativas e eventos futuros

## Escopo e baseline

Implementação focal da linha S08 da especificação em `docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md` (§9, tabela de cenários). O branch começa em `f37d527746da2e1b0d2336c321dd7c578db1d376` (`origin/main` observado no início do trabalho). O checkout principal e os deltas locais do avanço 20 ficaram intactos.

A spec pede que previsão futura não contamine o histórico, que o sinal de tarifas zero/negativas seja contabilizado corretamente e que compra/venda simultâneas sejam impedidas. O inventário do avanço 29 classificou S08 como parcial porque o MPC rejeitava tarifa negativa e não havia regressão de retirada de evento e sinal. Os avanços 11 e 16 registram os contratos anteriores do benchmark e dos conjuntos de candidatos MPC; este avanço mantém o protocolo de candidatos, cotação e commit já existente.

## Requisito → contrato → código → teste → evidência

| Requisito | Contrato aplicado | Código | Teste | Evidência |
| --- | --- | --- | --- | --- |
| Tarifa de compra/venda zero ou negativa é entrada MPC válida; os valores continuam finitos. | Só o preço de tarifa pode ter sinal livre. Limites de potência, taxa de exportação e custo de desgaste continuam finitos e não negativos. | `mpc._validate_input`; `Simulation.__init__`; schema `ForecastCorrectedEvent`. | `test_zero_and_negative_tariffs_are_finite_and_use_signed_objective`; `test_zero_and_negative_tariffs_keep_signed_energy_accounting`; regressão API para valores não finitos, arrays desalinhados e janela fora do horizonte. | `python -m unittest` e evidência E2E local. |
| O custo/receita usa o sinal matemático da tarifa. | Compra contabiliza `import_kwh × buy_price`; exportação contabiliza `export_kwh × (sell_price − export_fee)`, preservando desgaste e perdas do modelo atual. Preço de compra negativo gera crédito; preço de venda negativo é custo. | Objetivo do MPC e cálculo de margem em `mpc.py` e `simulation.py`; `api._mpc_input` injeta preços corrigidos. | Regressões MPC e simulação conferem custo de compra negativo, margem positiva correspondente, venda a preço negativo e HOLD com tarifa zero. O teste API confere finitude e margem da ação comprometida. | `browser-evidence.json`: compra `-0.50`, venda `-0.25`; screenshot desktop exibe os dois sinais. |
| Corrigir previsão não reescreve fatos passados. | `start_offset` é relativo ao próximo intervalo não comprometido: 0–31. Uma correção grava somente a previsão do horizonte corrente de 32 passos. O ledger recebe preço somente quando o passo correspondente é comprometido; então o override consumido é removido. | Evento durável `forecast.corrected`, `state.tariff_overrides`, `_tariff_at`, `_mpc_input`, `Simulation` reconstruída com preço corrente; limpeza de overrides após commit. | `test_s08_forecast_correction_and_withdrawal_preserve_committed_history`; E2E compara linha de ledger e prefixo de trace antes/depois e deixa o preço zero futuro fora do ledger. | `browser-evidence.json` registra `prior_ledger_rows_preserved: true`, `trace_prefix_preserved: true` e override zero no cursor 2 ainda não comprometido. |
| Retirar evento futuro invalida decisão antiga sem apagar seu registro. | Retirada remove apenas reserva ativa cujo cursor ainda precede o prazo. O evento original continua no prefixo do trace e a retirada é anexada como novo evento. | `ReservationWithdrawnEvent`; `Simulation.withdraw_reservation`; comando durável `reservation.withdrawn` no endpoint existente de eventos. A mutação comum versiona o estado e invalida conjuntos de candidatos e cotações emitidas. | Teste API confirma reserva removida, ledger e trace histórico preservados, cotações antigas invalidadas e decisão anterior como `STALE_PLAN`; E2E repete o fluxo pela interface/API. | `browser-evidence.json`: `withdrawn_reservation: swap-a`, `old_decision_fallback: STALE_PLAN`. |
| Importação/exportação no site e modos dos packs são exclusivos. | Nenhum plano nem commit pode importar e exportar ao mesmo tempo; um pack não pode carregar e descarregar no mesmo intervalo. | Restrições binárias e `validate_plan` em `mpc.py`; validação de preview/commit da simulação permanece ativa. | Regressão API verifica cada plano determinístico após a alteração; E2E verifica os candidatos recebidos da API e o passo comprometido. | `browser-evidence.json`: ambos os indicadores de simultaneidade são `false`. |
| Repetir a mesma entrada planejada dá resultado determinístico. | Para mesmo snapshot e entrada MPC, hash, ações e economias do conjunto de candidatos permanecem iguais; ids de emissão e timestamps de trace continuam sendo metadados operacionais. | O solver e a ordenação determinísticos existentes recebem o vetor de tarifas corrigido; eventos versionados impedem reutilizar entrada obsoleta. | Teste API compara hash, ações e economias de duas chamadas de plano com o mesmo estado corrigido. | `test_s08_forecast_correction_and_withdrawal_preserve_committed_history`. |
| Interface deve mostrar valores negativos e continuar utilizável por teclado e em telas estreitas. | Tarifas aparecem como BRL/kWh com sinal; correção informa que offset 0 é o intervalo não comprometido e que preço futuro só entra no ledger no commit. Botões têm nomes acessíveis, estado desabilitado e foco visível. | Formulário de correção, botão de retirada, formatter BRL e gráfico com overrides em `apps/web/src/App.tsx`; estilos e foco em `apps/web/src/index.css`. | E2E com Edge, API e Vite locais; navegação Tab/Enter; medição de `scrollWidth` versus viewport. Build, lint e testes web. | `negative-price-desktop-1280x720.png`, `result-desktop-1280x720.png`, `result-mobile-360x800.png` e `browser-evidence.json`. |

## Evidência de interface e transporte

O comando `npm run test:e2e:advance30` inicia uma API em loopback com SQLite temporário e Vite em uma porta loopback dinâmica. O navegador bloqueia qualquer origem que não seja `127.0.0.1`/`localhost`, o ambiente dos processos filhos contém apenas variáveis necessárias ao sistema e flags explícitas de provedores desativados, e o fluxo não chama avaliações externas. Ao terminar, o teste encerra navegador e serviços, confirma que as duas portas estão fechadas e remove o banco temporário. Saída zero do E2E atesta que essa verificação de limpeza passou.

No Edge, o botão de correção, a retirada no viewport móvel e o avanço do passo foram alcançados com Tab e acionados com Enter. Cada alvo reportou `:focus-visible` com outline sólido de 3 px. Em 1280×720, `document` e `body` mediram 1280 px; em 360×800, mediram 360 px. O teste não encontrou overflow horizontal nem erros JavaScript de página. O screenshot de preço negativo mostra `-R$0.50/kWh` e `-R$0.25/kWh`; depois do commit, o override de tarifa zero aparece no intervalo corrente e permanece fora do ledger. Após o E2E, uma segunda conexão às portas registradas 52218 (API) e 52219 (Vite) também confirmou ausência de listener.

## Validação executada

- `python -m unittest discover`: **152 testes passaram; 13 testes de PostgreSQL foram ignorados** por dependerem de `SWAPGRID_TEST_DATABASE_URL` apontando para um banco local descartável.
- `npm --prefix apps/web test`: **39 passaram**.
- `npm --prefix apps/web run lint`: passou sem avisos.
- `npm --prefix apps/web run build`: TypeScript e build Vite passaram.
- `npm --prefix apps/web run test:e2e:advance30`: passou com transporte local e navegador Edge; evidências em `docs/validation/advance30-s08-e2e/`.
- `git diff --check`: passou na revisão final, sem whitespace errors.

## Riscos, decisões em aberto e limites

- A spec não define uma política para retirar reserva vencida, já cumprida ou para cancelar obrigação contratual com taxa/compensação. O contrato implementado permite somente retirar reserva ainda ativa antes do cursor de vencimento; outros estados são rejeitados. Uma regra mais ampla precisa de decisão de produto.
- A spec não estabelece faixa plausível de tarifa. O contrato aceita qualquer valor finito com sinal livre; limites de potência, custo de desgaste e taxa de exportação preservam as restrições anteriores. Um teto/piso comercial precisa ser definido separadamente.
- Correções cobrem apenas os próximos 32 intervalos MPC, relativos ao cursor atual. Os preços e resultados continuam sintéticos no cenário Appendix A; a evidência não valida medição física, tarifa de concessionária ou previsão de produção real.
- A bateria de PostgreSQL não foi exercitada porque não havia banco descartável configurado. As regressões novas usam o contrato de API SQLite e o E2E usa SQLite temporário.
- Este avanço fecha a lacuna S08 descrita pelo inventário 29 dentro do modelo existente; não declara o produto inteiro pronto nem fecha outros itens de release.

## Arquivos de evidência

- [Saída estruturada do E2E](advance30-s08-e2e/browser-evidence.json)
- [Preço negativo em 1280×720](advance30-s08-e2e/negative-price-desktop-1280x720.png)
- [Resultado em 1280×720](advance30-s08-e2e/result-desktop-1280x720.png)
- [Resultado em 360×800](advance30-s08-e2e/result-mobile-360x800.png)

SHA-256 dos artefatos gerados:

| Arquivo | SHA-256 |
| --- | --- |
| `browser-evidence.json` | `8b1dd4dd7b26b26f53a058b6cf71d37c7112780e03f4946e7ca545d9684c63e9` |
| `negative-price-desktop-1280x720.png` | `f2c4e36dc34f949a78b2d86d5a5f5795675da00c8b7f4247398c3d4052603092` |
| `result-desktop-1280x720.png` | `309e779471bcd3e3af465d3d77391f15f5d87c6848651f54304a8508e967a941` |
| `result-mobile-360x800.png` | `cc32b4e424ef893a8a8404489f0d3bc4d6f394f2d75d54b0b51982eb4246df61` |

# Avanço 34 — S10: orçamento explícito do solver

**Base:** `f2b7e82096708630a662dd085b592ffdc59167c5` (Stage33, `origin/main` no início do avanço)
**Branch:** `codex/advance-34-s10-solver-budget`
**Classificação:** fatia sintética local; S10 permanece **PARCIAL**.

## Requisito → contrato → código

| Requisito da spec | Contrato nesta fatia | Implementação |
|---|---|---|
| §9/S10: solver sem solução ou acima do orçamento segue caminho seguro e visível; nenhum dado inventado; tempo e status registrados. | Cada chamada MILP recebe `time_limit=2.0` segundos. Mede-se duração com relógio monotônico; duração de parede acima de 2 s é rejeitada mesmo se o retorno disser ótimo. Só status ótimo, sucesso explícito e vetor completo são aceitos. O status público usa rótulos controlados (`OPTIMAL`, `TIME_LIMIT`, `INFEASIBLE`, `UNBOUNDED`, `SOLVER_ERROR`, `INCOMPLETE` e `NON_OPTIMAL`); texto arbitrário do solver não é exposto. | `mpc.py` define o limite, valida o resultado e inclui status/durações por solve em planos aceitos. Falhas carregam `status`, `elapsed_ms` e `time_limit_ms` em `PlanningError`. |
| Falha de planejamento não deve criar estado parcial. | Timeout ou outra falha de solve é propagada antes de persistir candidato; a API responde `503` com código estável `solver_budget_exceeded` para limite excedido e registra um evento `planner.unavailable` com apenas código, status e tempos. | `api.py` não cria `candidate_set`, `candidate`, `decision_quote` nem ledger na falha. A UI limpa seleção/cotação local, mostra o status e tempo, e conserva os controles já validados. |
| Resultado com `x` preenchido, mas não ótimo/incompleto, não pode ser aprovado. | Verifica-se status ótimo e comprimento completo do vetor antes de qualquer validação/uso de `x`. Falha do segundo objetivo também aborta o conjunto inteiro. | `test_mpc.py` cobre timeout com vetor `x` preenchido e confirma que o texto bruto do solver não vaza. `test_api.py` verifica resposta, trace e ausência de persistência parcial. `_candidate_from_json` continua lendo candidatos antigos sem reintroduzir mensagem arbitrária do solver. |

O alvo de p95 de 2 s da spec foi usado como referência para configurar o teto operacional de **2 s por solve**. O teto não demonstra p95 atingido. O modelo físico e a função objetivo não foram alterados.

## Testes e evidência executada

- `rtk python -m unittest discover -q`: **162 testes no total; 13 ignorados** por dependerem de `SWAPGRID_TEST_DATABASE_URL` para PostgreSQL descartável; os demais passaram.
- `rtk npm test`: **39 testes aprovados**.
- `rtk npm run lint`: aprovado.
- `rtk npm run build`: aprovado.
- `rtk npm run test:e2e:advance34`: aprovado no Microsoft Edge `158.0.4370.61`, com UI e API em loopback e SQLite temporário; provedores desligados e requisições do navegador restritas a loopback.

O E2E substitui `mpc.milp` somente no processo temporário da API por uma resposta sintética de limite excedido com `x` preenchido. A UI exibiu `Solver budget reached`; a resposta API e o trace registraram `TIME_LIMIT`, 1 ms medido e limite configurado de 2000 ms. Após a falha, SQLite continha 0 `candidate_sets`, 0 `candidates`, 0 `decision_quotes` e 0 linhas no ledger. Não houve chamada à rota de decisão/provedor. O foco por teclado foi visível com outline sólido de 3 px.

| Captura | Viewport | SHA-256 |
|---|---:|---|
| [solver-timeout-desktop-1280x720.png](advance-34-s10-solver-budget-evidence/solver-timeout-desktop-1280x720.png) | 1280×720 | `a944d7728a1f6aed729532d614000c93003f7b7aaefe0bd5260dd96ffb3bc9c8` |
| [solver-timeout-mobile-360x800.png](advance-34-s10-solver-budget-evidence/solver-timeout-mobile-360x800.png) | 360×800 | `ea1533e3a5ad6aaed31806ba55e2a5e650e77c3712d07f5f2aefae2851d2f466` |

As duas medições registraram `horizontalOverflow: false`. O JSON completo, incluindo resposta, evento de trace, metadados de foco, origem das requisições e portas/processos temporários, está em [evidence.json](advance-34-s10-solver-budget-evidence/evidence.json). As portas de teste fecharam após o E2E.

## Limites e pendências

- A chamada injetada retorna imediatamente para testar o caminho da resposta; o `elapsed_ms=1` é medição do tempo real dessa chamada sintética, não uma espera real de 2 s nem medida de performance do HiGHS.
- Não foi medido p50/p95, concorrência, CPU ou memória em cargas representativas. A configuração de 2 s pode reduzir a disponibilidade de planos em perfis mais pesados.
- A validação integrada de saídas incompletas dos especialistas em todos os papéis permanece fora desta fatia. Por isso S10 segue **PARCIAL** no inventário.
- A evidência é de simulador sintético local. Não houve chamada real de provedor, deploy, transação ou ação em equipamento.
- A evidência do avanço 33 foi preservada sem alteração.

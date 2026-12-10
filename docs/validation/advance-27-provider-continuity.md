# Advance 27 — Provider continuity

Data: 2026-12-10  
Worktree: codex/advance-27-provider-continuity  
Base commit SHA: 8c508f348eeb177d5c5cf3de0ac86fe3da16b072

## Requisito, implementação e evidência

| Requisito | Código e testes existentes | Evidência executada neste avanço |
|---|---|---|
| R01 — 429 do Groq, preservar trabalho concluído, manter inputs/versão e fazer um commit. | provider_routing.py mantém a ordem de provedores, abre circuito no 429 e não repete o mesmo provedor. test_provider_routing.py::test_429_honors_retry_after_and_falls_through_without_retrying_provider cobre o roteamento. test_api.py::test_evaluation_round_resumes_after_reopen_and_retries_only_pending_roles cobre retomada dos papéis pendentes. | No E2E pela UI/API, Mercado e Serviço completaram via Groq no snapshot 0. Uma nova avaliação de Mercado recebeu 429 do Groq e resposta válida do Cloudflare. Hash e versão de entrada coincidiram entre as tentativas; a rodada salva e o Serviço não foram reexecutados. Depois das avaliações somente de leitura, a UI submeteu um passo: um POST, cursor 1, versão 1 e um evento adicional no trace. |
| R02 — resposta depois do timeout não reabre a decisão nem altera margem/estado. | O transporte de produção aplica prazo total; test_provider_routing.py::test_provider_transport_enforces_total_wall_deadline_for_slow_stream usa um servidor HTTP local lento. test_api.py::test_evaluation_round_takeover_fences_late_sqlite_worker e test_evaluation_round_discards_late_decision_after_snapshot_change cobrem fencing e resultados obsoletos. | O stub injetado devolveu timeout do Groq após 0,2 s e registrou uma resposta sintética válida chegando depois do prazo. O endpoint real da API concluiu com Cloudflare; o recibo tardio não foi aceito. A rodada salva, versão, ledger/margem e trace permaneceram iguais ao estado assentado. |
| R03 — três provedores indisponíveis, fallback DETERMINISTIC, snapshot, limites e replay. | test_api.py::test_three_provider_failures_return_identified_deterministic_fallback cobre Groq 429, Cloudflare 503, Gemini 503 e fallback determinístico. test_exhausted_global_daily_quota_returns_deterministic_without_transport, test_global_and_provider_daily_attempt_limits_are_persisted e test_provider_routing.py::test_429_honors_retry_after_and_falls_through_without_retrying_provider cobrem limites e não repetição. O replay estático é coberto pelo E2E do avanço 26. | No E2E integrado, a quarta rodada da mesma sessão retornou DETERMINISTIC / live_quota_exhausted sem chamada ao transporte. Em sessão nova, Groq já estava indisponível após o 429 anterior e não foi chamado novamente; Cloudflare e Gemini retornaram 503. O endpoint exibiu DETERMINISTIC / provider_unavailable, sem alterar snapshot ou trace. O browser abriu /replay/, avançou para o intervalo 1 e não fez chamadas de API ou externas durante o replay. A prova unitária executada confirmou separadamente as três falhas HTTP no mesmo fluxo de assessment. |

## Limite observado de R01

A rodada coordenada atual só tem dois papéis que usam provedores: Mercado e Serviço. Saúde e capacidade usam regras locais e o Decisor também é local. Por isso, não existe hoje um terceiro papel LLM pendente dentro dessa mesma rodada após Mercado e Serviço concluírem. O E2E demonstra o 429 numa avaliação de Mercado posterior, preserva a rodada já concluída e faz failover somente para essa avaliação pendente. O teste de retomada prova papéis pendentes separadamente, mas a combinação literal “429 dentro da mesma rodada depois de Mercado e Serviço, com outro papel LLM pendente” não é exercitável pela arquitetura atual. Não foi criado um papel artificial nem alterada a lógica de produção para fabricar esse caso.

No cenário integrado R03, o circuito do Groq permaneceu aberto pelo 429 anterior; portanto, o roteador corretamente não fez outra chamada ao Groq. Cloudflare e Gemini retornaram 503 nesse cenário. A afirmação de três falhas HTTP na mesma avaliação vem do teste backend test_three_provider_failures_return_identified_deterministic_fallback, não do recibo E2E integrado.

## Comandos e resultados

Todos os provedores foram simulados pelo provider_transport injetável de create_app; o stub é in-process e não abre conexões externas. Os valores de credencial do harness são placeholders locais sem validade. O servidor temporário ouviu somente em 127.0.0.1:4191 e foi encerrado; depois do encerramento, a porta não tinha listener.

| Comando | Resultado |
|---|---|
| rtk proxy npm --prefix apps/web ci --offline --ignore-scripts --no-audit | OK; 30 dependências restauradas do cache local; lockfile sem alteração. |
| rtk proxy python -m py_compile scripts/provider_continuity_e2e_server.py | OK. |
| rtk proxy npm --prefix apps/web run build | OK; TypeScript e Vite 8.4.2. |
| rtk proxy npm --prefix apps/web run lint | OK. |
| rtk proxy npm --prefix apps/web run test | OK; 39 testes web. |
| rtk proxy python -m unittest test_api.ApiContractTest.test_three_provider_failures_return_identified_deterministic_fallback test_api.ApiContractTest.test_exhausted_global_daily_quota_returns_deterministic_without_transport test_api.ApiContractTest.test_evaluation_round_resumes_after_reopen_and_retries_only_pending_roles test_api.ApiContractTest.test_evaluation_round_takeover_fences_late_sqlite_worker test_api.ApiContractTest.test_evaluation_round_discards_late_decision_after_snapshot_change test_api.ApiContractTest.test_market_assessment_discards_late_result_after_snapshot_change_without_ledger_effects | OK; 6 testes. |
| rtk proxy python -m unittest test_api.ApiContractTest.test_global_and_provider_daily_attempt_limits_are_persisted | OK; 1 teste. |
| rtk proxy python -m unittest test_provider_routing.ProviderRoutingTests.test_429_honors_retry_after_and_falls_through_without_retrying_provider test_provider_routing.ProviderRoutingTests.test_provider_transport_enforces_total_wall_deadline_for_slow_stream test_provider_routing.ProviderRoutingTests.test_routing_deadline_prevents_transport_and_clamps_timeout | OK; 3 testes. |
| rtk proxy python scripts/provider_continuity_e2e_server.py + rtk proxy npm --prefix apps/web run test:e2e:advance27 | OK; Edge 158.0.4370.61, API e UI reais em loopback e transporte fake. |
| rtk git diff --check | OK. |

## UI e evidências

Edge 158.0.4370.61, build de produção local. Teclado: Tab encontrou foco visível no início, rodada, avaliações de Mercado/Serviço, fallback, passo e controles do replay; Enter ativou as ações. Sem erros de página, console ou respostas HTTP com erro. Nenhuma requisição externa do browser.

| Viewport | Medição |
|---|---|
| 1280 × 720 | largura do documento e corpo 1280 px; sem overflow horizontal. |
| 360 × 800 | largura do documento e corpo 360 px; sem overflow horizontal. |
| Replay, 360 × 800 | sem overflow; skip link e Next interval tiveram foco visível; intervalo 1 de 96 carregado. |

Arquivos gerados pelo E2E:

- [Recibo browser/API](advance-27-e2e/browser-evidence.json)
- [Chamadas ao transporte fake](advance-27-e2e/provider-calls.jsonl)
- [Rodada Mercado/Serviço](advance-27-e2e/desktop-1280x720.png)
- [Rodada em celular](advance-27-e2e/mobile-360x800.png)
- [Fallback determinístico](advance-27-e2e/deterministic-fallback-1280x720.png)
- [Fallback determinístico em celular](advance-27-e2e/deterministic-fallback-360x800.png)
- [Replay estático em celular](advance-27-e2e/replay-360x800.png)

## Escopo

Nenhuma lógica de produção, dependência ou lockfile foi alterada. Sem chaves válidas, provedores live, inferência local, equipamento, deploy, licença ou hospedagem pública. O replay verificado é o artefato estático sintético do repositório. Hospedagem pública, validação live e decisão de licença continuam pendentes; este avanço não declara o software completo.

# Avanço 9 — smoke da Control Room

**Data:** 2026-12-09

**Ambiente:** Vite em `127.0.0.1:5173`, FastAPI em `127.0.0.1:8000`, SQLite criado em diretório temporário. O middleware temporário do smoke atrasou cada `POST /step` em 1,5 s para observar a pausa durante um commit; não alterou o código da API.

## Navegador, viewports e acessibilidade

- **Desktop:** viewport 1280×720; `clientWidth` e `scrollWidth` 1265 px por causa da barra vertical. Na reinspeção, controles, KPIs, relógio/cursor e gráfico ficaram lado a lado; o eixo mostrou `+0`, `+6`, `+12`, `+18` e `+24 h`, explicitamente decorridos desde o início do cenário. Nenhum elemento passou da largura útil.
- **Mobile:** viewport 360×800; `clientWidth` e `scrollWidth` 345 px com a barra vertical. A hierarquia virou coluna, o gráfico e os rótulos do eixo ficaram visíveis, e a busca por elementos fora da largura útil não encontrou overflow. Na primeira inspeção, o texto da etiqueta `DETERMINISTIC` ficava cortado; reduzi padding/fonte abaixo de 380 px. Após a correção, as duas etiquetas caberam sem clipping.
- O relógio exibiu `2026-01-01 17:00 UTC` e `2026-01-01 14:00` em `America/Sao_Paulo`; cursor 0 mostrou compra R$0,35/kWh e venda R$0,20/kWh do perfil `appendix-a-variant-synthetic-v2` recebido pela API.
- Fluxo de teclado reinspecionado: Tab de `Refresh state` chegou ao rádio selecionado; Tab seguinte focou `Advance one step`; Enter comitou um passo MPC. Após a resposta e a atualização do snapshot, o foco permaneceu no botão e `:focus-visible` exibiu contorno dourado sólido de 3 px. A faixa de execução indicou `NEXT STEP · deterministic-mpc`, coerente com a estratégia selecionada.
- A inspeção usou a árvore DOM acessível e foco do navegador; não houve teste com leitor de tela.

## Fluxos executados

- Criar run, avançar baseline e depois MPC manualmente. A trace mostrou `plan.created` imediatamente antes do commit MPC; cursor e versão avançaram uma vez por commit.
- No replay MPC, avançar do cursor 1 ao 3 gerou duas sequências `plan.created` → `step.committed`, em versões sucessivas, e terminou pausado no cursor 3. Isso confirmou novo planejamento após recarregar cada snapshot.
- No replay baseline com `POST /step` atrasado, pressionei Pause com cursor 2 e o estado “Pausing after current request”. O commit em andamento concluiu até cursor 3; a UI ficou pausada no cursor 3 e não iniciou outro intervalo durante a espera de observação.
- Reset criou um run com cursor 0, ledger vazio e uma entrada `run.created`. A leitura SQLite depois do reset encontrou quatro runs: cursores 4, 1, 3 e 0; os três históricos permaneceram armazenados.
- Os runs foram sintéticos e locais. Nenhuma credencial, serviço externo, pacote novo ou comando físico foi usado.

## Build, lint e contrato final

- `rtk npm run build` — passou.
- `rtk npm run lint` — passou.
- `rtk run "python -m unittest discover -v"` — 22 testes passaram.
- O teste existente de término de replay também verifica relatório no cursor 96, unidades, `trace_id` e 97 eventos (run criado + 96 commits). O percurso visual não foi executado até o fim; o fim e relatório foram verificados pelo contrato API.
- `apps/web/package.json` não define harness de teste JavaScript separado; a jornada foi verificada no navegador pelo smoke manual descrito acima.

## Limites observados

Preços, perfil, energia, desgaste e margem são sintéticos. Cada plano MPC projeta 32 intervalos (8 horas), mas só a primeira ação entra no ledger. O motor ainda não tem eventos que consumam uma bateria na troca, recebam seu retorno ou reinsiram packs retornados.

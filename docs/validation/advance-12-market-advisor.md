# Advance 12 — Mercado advisor

## Protocol and limits

The read-only `POST /v1/runs/{run_id}/market-assessment` endpoint sends one server-built snapshot to the optional Groq adapter. Its `market-assessment.v1` Pydantic contract includes `snapshot_version`, a SHA-256 `input_hash`, `OK` / `DEGRADED` / `ABSTAIN`, a short qualitative summary, enumerated risk codes, and evidence references. The payload contains only the current synthetic tariff facts, replay cursor, profile version, and backend-created evidence IDs with an allowlist. It omits pack identifiers, run identifiers, the ledger, future prices, arbitrary user text, and dispatch actions.

The server validates strict JSON/Pydantic shape, contract version, snapshot version, input hash, summary, risk codes, and evidence allowlist. It rereads the snapshot after the provider response; drift is rejected. A summary containing digits, spelled-out numbers, currency tokens, power units, or evidence-ID syntax is rejected. The endpoint does not write to the run, ledger, or trace. It has no tools, fallback model, retry, persistence, price generation, kW selection, or dispatch authority.

The adapter uses Groq Chat Completions with strict JSON Schema and `openai/gpt-oss-20b`, an 8-second socket timeout, and a 384-token completion limit. The provider key is read only by the API process from `GROQ_API_KEY`; the UI does not receive it. Missing key, provider/network/timeout failure, invalid output, unknown evidence, missing current market data, or snapshot drift returns `UNAVAILABLE` / `ABSTAIN` with no model/provider claim. A live provider call was not made.

## Verification

- `python -m unittest discover -v`: 39 tests passed, including the final summary guard for number words and power units.
- `npm test`: 3 component tests passed; `npm run lint` and `npm run build` passed.
- Provider tests inject a stub. Cases cover valid allowlisted evidence, malformed JSON, invented evidence, contract/snapshot version mismatch, hash mismatch, generated numeric/power summaries, missing secret, and unavailable response without run/ledger/trace mutation.
- No new runtime dependency or test framework was added.

## Local browser observation

- Local UI/API used loopback and a temporary SQLite database; `GROQ_API_KEY` was explicitly empty in the API process. Pressing the UI action therefore produced `UNAVAILABLE` / `ABSTAIN`, without a provider call.
- Desktop inspection used an Edge screenshot of 1036×682 with the advisor card and unavailable status visible. The action was keyboard reachable, showed the existing gold focus outline, and Enter requested the assessment.
- Mobile inspection used Edge device emulation set to 360×800. The advisor, status, and action fit within the visible content width; no horizontal clipping was apparent. Tab navigation reached the action with a visible gold focus outline; Enter repeated the request and left the result `UNAVAILABLE` / `ABSTAIN`.
- The browser tool did not provide DOM `clientWidth` or `scrollWidth`; no DOM overflow measurement or screen-reader user test is claimed. The emulated mobile screenshot was displayed scaled within the desktop DevTools window.

The UI checks cover the local synthetic interface only. They do not establish provider behavior, assistive-technology user testing, market profitability, hardware behavior, or deployment readiness.

## Reproduction

From the repository root:

```powershell
python -m unittest discover -v
```

From `apps/web`:

```powershell
npm test
npm run lint
npm run build
```

To inspect the UI locally, start the API and Vite using the existing README instructions. Leave `GROQ_API_KEY` unset or empty to reproduce the safe unavailable state. Do not infer provider connectivity from this local run.

# Memecoin Dual-Model Paper Research Desk

**Simulation only.** $100 virtual funds per model. No wallet connection, no signing,
no real orders, no buy/sell alerts, no profit claims. The "$100 → $1,101" story in
the source doc is an unverified anecdote, not a typical or guaranteed outcome.
Memecoins can lose most or all of their value. Educational, not financial advice.

## One-command launch
```bash
cd ~/workspace/memecoin-research-desk && python3 dashboard.py
# open http://127.0.0.1:8765
```
Headless replay + report:
```bash
python3 desk.py        # writes output/report.json and output/log.jsonl
python3 -m unittest discover -s tests -v
```

## How it works
- **Astra analyst** and **Grok reviewer** assess the same timestamped snapshot
  independently. Without API keys both run as clearly-labeled **MOCK** adapters
  (Grok mock uses a more skeptical lens, so disagreements show in the log).
  Optional real APIs: set `XAI_API_KEY` (Grok) and/or `ASTRA_API_KEY`+`ASTRA_API_URL`
  in your environment — keys are read from env only, never stored or logged.
- **Score** is a descriptive 0–100 evidence rubric (liquidity, volume/liquidity,
  holders, concentration, mint/freeze authority). It is **not** a calibrated
  probability of profit.
- **Paper simulator** is separate from model decisions, with a **separate $100
  ledger per model** (profits are never double-counted), hypothetical 0.25% fees
  and liquidity-based slippage, stale/invalid snapshot rejection, and end-of-replay
  hypothetical liquidation.
- **Data**: `data/fixtures.json` — fictional SIM tokens invented for offline testing,
  not real market data. Replace with your own recorded snapshots (same schema) to
  replay real observations; keep source + timestamp on every row.

## Files
- `desk.py` — adapters, rubric, paper ledgers, replay engine, CLI
- `dashboard.py` — local stdlib dashboard (127.0.0.1:8765, `/report.json` for JSON)
- `data/fixtures.json` — offline replay fixtures
- `tests/test_desk.py` — automated tests
- `output/` — generated report + research log (simulation-labeled)

## Limitations
Mock scores are a fixed rubric, not intelligence. Fixture results prove the plumbing,
not any strategy. Nothing here predicts returns; verify any real data source's
freshness and completeness before trusting a replay.

## Live Read-Only side (added Dec 26, 2026)
Dashboard now has two tabs: **Paper** and **Live Read-Only**.
- `live.py` reads PUBLIC data only: Solana public RPC (`getBalance`,
  `getTokenAccountsByOwner` — hard allowlist, write methods blocked in code)
  and DexScreener public market data (source+timestamp stamped; unknown
  holders/authority flagged with conservative defaults, never invented-good).
- "Connected wallet" = paste a **PUBLIC address only** into `config.json`
  (`public_address`, see `config.example.json`) or `SOLANA_PUBLIC_ADDRESS`.
  Watch mints go in `watch_tokens`. Validation REJECTS seed phrases and
  private-key-length strings. **Never enter a seed/private key anywhere.**
- No signing, transactions, orders, or swaps exist in this codebase
  (audited by tests). Same Astra/Grok scoring on live snapshots; research only.
- Tests: `python3 -m unittest discover -s tests -v` (22 tests: paper + live
  mock RPC/API, failure modes, allowlist, no-signing audit).

## Live paper trading (added Dec 26, 2026)
`python3 paper_live.py` runs one cycle: polls watch tokens + DexScreener
boosted/trending Solana tokens (adds liquid >$50k newcomers, max 12 watch),
enriches with read-only on-chain mint/freeze authority + top-10 concentration,
scores Astra/Grok, paper-enters at score >=45 (20% of cash, 0.25% fee +
slippage), paper-exits below 40, take-profit paper-sells at +50% vs entry
and stop-loss at -30% (configurable: `take_profit_pct`/`stop_loss_pct` in
`config.json`). Realized P&L is recorded on every close and summed per ledger. Persistent separate $100 virtual ledger per
model in `output/paper_live_state.json`; append-only `output/paper_live_log.jsonl`.
Real prices, virtual money only — no wallet/keys/signing/orders.
Proposed schedule: every 15 minutes via cron running `python3 paper_live.py`
(file lock prevents overlap; DexScreener/RPC public rate limits respected).

## OpenRouter free AI-autonomous models + 5 ledgers (updated Dec 30, 2026)
Five ledgers, separate $100 virtual ledger each. **Astra analyst** and
**Grok reviewer** are the original rubric mocks, unchanged (enter >=45 at
20% of cash, exit <40; ledgers preserved). **Particle-1 analyst**
(`particle-ai/particle-1:free`) and **INTELLECT-4 reviewer**
(`prime-intellect/intellect-4:free`) are **AI-autonomous** (switched
Dec 30, 2026 from GLM 5.3/Nemotron, whose free tiers 429'd every round;
flat $100 ledgers carried over under the new names): each decision
round, the model gets the full snapshot of every watch token plus its own
portfolio (cash, equity, positions with entry/current/unrealized P&L, recent
trades) in ONE batched OpenRouter call and decides **buy / sell / hold +
position size with reasoning** per token. There are **no rubric entry/exit
gates** for these two — they can buy a rubric-10 token or sell a rubric-85
holding. Buys size as % of cash (adding to a held position allowed,
weighted-average entry); sells can be partial (% of position). Each model's
latest real AI round is persisted in state as `last_ai_decisions`
(timestamp, buy/sell/hold summary, per-token action + reasoning) and shown
under **Last AI decisions** on the dashboard; budget-exhausted and
between-round holds never overwrite that reasoning.
Hard safety kept for all five: paper only, take-profit +50% / stop-loss -30%
force-close checked every 5-min cycle before any decision (never re-bought
the same cycle), 0.25% fee + slippage, sizes clamped to cash/position.
Budget: free tier is ~50 requests/day per key, so AI rounds are paced by
`ai_autonomous_interval_minutes` (default 30, budget-capped) under the
per-key daily budget guard `ai_daily_budget` (48/key, persisted per key,
counts attempts, resets UTC); between rounds the AI models hold. A round
only starts if both models can call. Budget exhausted / API failure ->
hold, labeled, never a silent rubric trade. No key / AI disabled ->
clearly-labeled **MOCK fallback** on the rubric so the local desk keeps
running.
Keys: set `OPENROUTER_API_KEY` in the environment only (local cron env
and/or Render env var, `sync: false` in render.yaml). Optionally set
`OPENROUTER_API_KEY_2` (second account/key): key1 is used until its
48/day budget is spent or OpenRouter returns 429, then calls rotate to
key2 — 96 requests/day total with both keys. Never put keys in
config.json, state, or logs — the code never stores or prints them (only
the slot name key1/key2 appears in decision modes). Model IDs
configurable: `ai_analyst_model` / `ai_reviewer_model` in config.json.

## Reviewer auto-swap on repeat 429 (Dec 30, 2026)
John: "If INTELLECT gets 429 again, then I want you to switch it out."
The reviewer ledger now auto-swaps down a free-only chain (exact IDs
verified against OpenRouter's public `/api/v1/models` catalog):
INTELLECT-4 (`prime-intellect/intellect-4:free`) -> Nemotron 3.5
Lightning (`nvidia/nemotron-3.5-lightning:free`) -> Flint 1.1
(`recursive/flint-v1.1:free`) -> Nemotron 3 Ultra
(`nvidia/nemotron-3-ultra-550b-a55b:free`) -> Free Models Router
(`openrouter/free`, last resort, identity varies per call). GLM/Gemma
are excluded (429-saturated Dec 30). Trigger: a round 429s on >=2
distinct keys with no success, or 2 consecutive all-429 rounds; a
one-key 429 followed by success never swaps. Swap is immediate with a
same-cycle retry on the new model (model-specific key cooldowns cleared;
daily attempt counts and daily-cap exhaustion are NOT reset), ledger
cash/positions/trades carry over under the new name, Particle-1 and the
other ledgers untouched, swap reason/time shown on the dashboard and
persisted in state (`reviewer_fallback`, survives restarts via Gist).
Paid model IDs are refused by a guard (`is_free_model_id`).

## Copycat fifth ledger: smart-money accumulation (Dec 30, 2026)
John approved a copy-trading/smart-money ledger, pure rules, no AI.
Honest data check: GMGN's smart-money leaderboard API returns 403 to
scripted requests, Birdeye wallet-PnL needs a key/paid tier, and Solana
public RPC `getSignaturesForAddress` 429s — so mirroring proven wallets
anywhere is not feasible free/keyless. **Copycat (smart-money
accumulation)** is the closest honest proxy, labeled as such: GeckoTerminal's
free keyless pool-trades API (wallet/side/price/volume per trade) on watch
tokens; signal = >=3 distinct wallets buying >=$50 each, >=$300 buy volume
vs <=1/3 sell volume in 20m, no wallet >60% of buys (wash guard), mint+freeze
revoked, top10 <=60%, liquidity >=$25k. Entry $5 at the CURRENT price when
the 5-min cycle sees it (delay + premium vs their average entry recorded;
chasing >30% above their average is skipped), max 5 open, TP +50% / SL -30%,
72h max hold, 24h re-entry cooldown. If proven wallets are ever added to
config `copycat_wallets`, their buys on watch tokens trigger directly
(true copy, watch-universe only). Dashboard shows every signal/skipped
near-signal with wallets and evidence.

## Persistence + up to 4 OpenRouter keys (Dec 28, 2026)
Render free-tier disk is ephemeral: restarts used to wipe all ledgers,
the cycle count, AI budget counters and last AI decisions. State is now
mirrored every cycle to a secret GitHub Gist via `state_store.py` (stdlib
only). On load, local vs gist: whichever has more cycles wins, so a restart
seed never clobbers real ledgers. Dashboard shows the persistence backend
and any error. Env vars John sets on Render (values never in code/logs):
- `MEMECOIN_STATE_GIST_ID` — secret gist id holding `paper_live_state.json`
- `GITHUB_GIST_TOKEN` — classic PAT with ONLY the `gist` scope
Unconfigured = local file only, labeled on the dashboard; trading never
blocks on a gist failure.

OpenRouter keys: `OPENROUTER_API_KEY`, `OPENROUTER_API_KEY_2`,
`OPENROUTER_API_KEY_3`, `OPENROUTER_API_KEY_4` (48 req/day each, 192 max).
Rotation is least-used-first across distinct keys. Duplicate values pasted
into two env vars are collapsed and warned about on the dashboard (they add
no budget — the Dec 28 "96/96 but one key zero uses" case). `TRADER_KEY` is
accepted as an alias for key3 (rename to `OPENROUTER_API_KEY_3` when
convenient). Note the dashboard AI counter counts attempts and marks a key
exhausted (48) on a 429, so it can read higher than OpenRouter's use count.

## Dec 31, 2026: Astra retired, LFM 3 slot, Nemotron + Copycat fixes
John retired the Astra rubric mock (worst ledger, churn/re-entry bleed).
Its record is archived in state `retired_ledgers` (not wiped); the slot
is now **LFM 3 analyst** (`liquid/lfm-3-1.7b:free`, verified $0 in the
OpenRouter catalog), AI-autonomous like Particle-1, starting a fresh
$100 for a fair best-fit test. Nemotron 3.5 Lightning's empty/truncated
rounds: it ignores `reasoning_effort` (not in its supported parameters),
so reasoning burned the token budget — requests now cap reasoning at
512 tokens and salvage decisions from the reasoning field if content is
empty. Copycat: buy/sell ratio threshold 3.0 -> 1.5 (real signals ran
0.3-2.1) and the top10 guard no longer blocks on >=99% (unknown data —
pool accounts included, every live token reads ~100%); authority,
liquidity, anti-chase and wash guards unchanged. Paper only.
Update same night: LFM 3 never completed a round (empty content,
finish_reason=length, even compact output at 8k tokens) and never
traded, so the slot moved to **Nano Omni analyst**
(`nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free`, $0 verified),
renaming the untouched $100. Nemotron Lightning completed its first
full compact round Dec 31 05:37 UTC. Copycat made its first trade
Dec 31 05:16 UTC: $5 into three, 11 size buyers, buy/sell ratio 1.77
(would have been skipped under the old 3.0 threshold).

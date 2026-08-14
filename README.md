# Meteora DLMM Telegram Position Monitor

A read-only Telegram bot that watches your **Meteora DLMM (concentrated liquidity)**
open positions on Solana, lets you set per-position **Take-Profit / Stop-Loss** against
your **current liquidity value**, and auto **"zaps out" 100% → SOL** when a level hits —
so your capital is protected from deeper impermanent loss.

Data comes from Meteora's public read-only **DLMM Data API**
(`https://dlmm.datapi.meteora.ag`) — no private key is required for monitoring.

> ⚠️ **Security notice**
> Monitoring is 100% read-only and safe to run with only your **public wallet address**.
> The only feature that moves funds is **Auto Zap Out (live execution)**, and it is
> **disabled by default (dry-run)**. See [Auto Zap Out](#auto-zap-out) before enabling.

---

## Features

- Click-to-use **menu with icon buttons** (pinned below the chat box) and a **🔙 Back**
  button on every report.
- `/positions` — full snapshot of every open position:
  - My Liquidity (current position value in USD, per-token breakdown)
  - PNL ($ and %, vs deposits)
  - Claimable fees (unclaimed swap fees, per token)
  - Current position within your range as an **ASCII progress bar**
  - Per-position **TP / SL** status line
- **Per-position TP/SL** — tap a position's ⚙️ button and pick:
  - **Set TP**: `+2% +5% +10% +15%`
  - **Set SL**: `-5% -10% -15%`
  - **Set SL (price)**: `-5% -10% -15% -20%` below the range edge.
  - Turn each off independently.
  - **TP and SL are evaluated against the position's PnL %** (profit/loss vs your
    deposits, taken live from the API). TP fires when PnL ≥ your level; SL when
    PnL ≤ its level. Price SL fires when the price falls X% below the lower range
    edge. Any trigger → **auto zap-out 100% → SOL** (executed immediately, no button
    when live).
- **🔁 Auto-Rebalance** (per position) — when the price runs more than
  `REBALANCE_UP_PCT` (default **+10%**) above your range's upper bound, the bot
  closes to SOL and reopens a position of the **same size & composition** around the
  current price (reopen is experimental; see below).
- Background monitor polls every `SCAN_INTERVAL_SEC` (default 300s). On a TP/SL hit it
  **executes the zap-out automatically** (in live mode) and sends a Telegram notification
  with the result; in dry-run it only alerts.
- **Discovery alerts** (scans all pools every `DISCOVERY_INTERVAL_SEC`, default 300s /
  5 min; stays silent when nothing qualifies):
  - 📈 **High volume** — alerts when any pool's **average volume exceeds
    `VOLUME_AVG_PER_MIN` (default $750)/min** over the last 5 minutes, showing the
    top pools ranked by that 5-minute activity.
  - 🆕 **New pool deployments** — alerts when a brand-new DLMM pool is created with
    TVL above `NEW_POOL_TVL_THRESHOLD` (default $10K).
  - Every alert's title is **bold** for easy reading; names only, addresses shortened.
    Tune thresholds in `.env`.

## Quick start

```bash
cd meteora-dlmm-bot
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# edit .env:
#   TELEGRAM_BOT_TOKEN  from @BotFather
#   TELEGRAM_CHAT_ID    your numeric user id (talk to @userinfobot)
#   WALLET_ADDRESS      the public wallet holding your DLMM positions
#                       (read-only; keep it as-is)

python bot.py
```

Open your bot in Telegram and run `/start`.

## Menu & commands

The icon menu is pinned below the chat box: `📊 Positions · 🔄 Refresh · 📋 Status · 🎯 TP/SL`.

| Command            | Description                                              |
| ------------------ | -------------------------------------------------------- |
| `/start` `/menu`   | Welcome / show the main menu                              |
| `/positions [q]`   | Snapshot of all positions (filter by pool/token pair)     |
| `/status`          | Monitor config & how many positions have TP/SL armed      |
| `/refresh`         | Run one scan now and refresh the report                   |
| `/tpsl`            | Pick a position to configure its TP/SL                    |
| `/zapout [q]`      | Execute zap-out (only when LIVE mode is enabled)          |

## Auto Zap Out (per-position TP/SL)

**How a level works.** TP and SL compare the position's **live PnL %** (from the
DLMM Data API) against your chosen levels. Price SL compares the pool's active price
to your range's lower edge:

```
PnL% >= +TP%  →  TP hit     → zap out 100% → SOL
PnL% <= −SL%  →  SL hit     → zap out 100% → SOL
price < minPrice * (1 − SL-price%)  →  price SL hit → zap out 100% → SOL
```

When a level hits, the bot raises the alert and — **unless dry-run is on — executes the
zap-out immediately**, with no button press needed. Levels are stored per position in
`state.json`; turning a side off, or setting it again, resets its trigger.

**Auto-Rebalance.** Enabled per position (`🔁 Auto Rebalance` in the ⚙️ menu).
When `price > maxPrice * (1 + REBALANCE_UP_PCT/100)` (default 10% above your upper
bound), the bot closes the position and zaps out to SOL, then reopens a new position
of the **same USD size, same X/Y composition, same range width**, and — crucially —
**the same per-bin liquidity strategy** as the closed one: it reads the position's
on-chain `liquidity_shares` before closing and re-deposits with the identical
relative weight profile across the shifted bins (via DLMM `add_liquidity2`).
The reopen step is **experimental** and off by default (`REBALANCE_REOPEN=false`) —
till you validate it on devnet, the bot still closes to SOL automatically so your funds
stay safe, but it won't re-deploy.

**What "zap out" executes** (when not in dry-run):
1. `ensure_ata` — create any missing token accounts for X / Y (and the target SOL).
2. `remove_liquidity2` — withdraw 100% of every bin of the position.
3. `claim_fee2` — claim unclaimed swap fees.
4. `close_position2` — close the position and reclaim rent.
5. Jupiter swap — convert the remaining tokens into **SOL**, so you exit in a single asset.

**Safety defaults:**
- `AUTO_ZAP_DRY_RUN=true` is the default. In dry-run the bot only plans and alerts;
  it never builds/sends a transaction.
- Even in live mode, the DLMM transaction is **simulated on-chain** first and aborts
  if simulation fails, before anything is broadcast.

**Enabling live execution (at your own risk):**

```bash
AUTO_ZAP_DRY_RUN=false
```

and place your keypair as a JSON array of 64 bytes at `wallet.json`, e.g.:
`[34,51,12,...,255]` (same format as `solana-keygen new --outfile wallet.json --no-bipa39-passphrase`).

> 🔴 The on-chain execution path was built against the public DLMM IDL and
> follows the reference SDK, but it has **not** been validated against a funded
> test wallet in this project. **Before funding it with real money:** run in
> dry-run, then run `/plan`, then try one small position on devnet/with a test
> amount. The transaction builder relies on: `remove_liquidity2`, `claim_fee2`,
> `close_position2`, bin-array PDA derivation
> (`["bin_array", lb_pair, index_i64]`, 70 bins/array, floor alignment), the
> `__event_authority` PDA, and reserve PDAs (`[lb_pair, mint]`).

## How it works

```
┌────────────┐   GET /portfolio/open (read-only)   ┌──────────────────────┐
│ Meteora    │ ◄────────────────────────────────── │  Monitor (polls)     │
│ DLMM Data  │                                      │  TP/SL vs baseline   │
│ API        │ ──► /positions/{pool}/pnl           │  ASCII range bar     │
└────────────┘                                      └──────────┬───────────┘
                                                               │ alert / button
                                   ┌───────────────────────────▼────────────┐
                                   │  Telegram bot (icon menu + 🔙 Back)     │
                                   │  per-position ⚙️ TP/SL editor           │
                                   └───────────────────────────┬────────────┘
                                                               │ (optional, LIVE)
                                   ┌───────────────────────────▼────────────┐
                                   │  ZapOutExecutor: DLMM remove/claim/close│
                                   │  + Jupiter swap → SOL                  │
                                   └─────────────────────────────────────────┘
```

## Project layout

```
bot.py                    entrypoint (starts Telegram + monitor loop)
meteorabot/
  api.py                  Meteora DLMM Data API client
  models.py               Position / PoolSummary / UnrealizedPnl models
  formatting.py           ASCII range bar + USD/PCT helpers + message builders
  monitor.py              polling loop, per-position TP/SL evaluation
  store.py                tiny JSON state (per-position TP/SL, baselines)
  dlmm_ix.py              Solana instruction builders + PDA derivations (DLMM)
  zapper.py               auto zap-out executor (dry-run first, simulation guard)
  discovery.py            all-pool scanner: 5m volume & new-pool alerts
  bot_handlers.py         Telegram icon menu + inline navigation + TP/SL editor
tests/                    pytest suite (formatting, PDA/ix bytes, TP/SL logic)
```

## Disclaimer

This is a personal tool, not financial advice. Live execution moves real tokens and
can be affected by price movement, network congestion, and program upgrades. Meteora
may change program behaviour; re-verify the instruction builders (IDL) on upgrades.
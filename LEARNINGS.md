# Engineering Learnings & Guard-rails

A living reference consolidating every recurring failure we have debugged and the
rules that prevent them from coming back. Add new incident summaries here whenever
we fix something.

## Core principle

**The on-chain state is the only source of truth.** The RPC can be slow/faulty and
the Meteora data API can be stale/irregular. Never decide an outcome from an
unreliable reading alone, and never leave an action unresolved without a recovery
path.

---

## Recurring failure classes

### 1. RPC / finality ambiguity
- Symptoms: `transaction did not confirm in time`, `BlockhashNotFound`, `429`.
- A signed tx either lands (poll times out) or reverts — we can't always tell.
- Caused: false SL closes, "drained shell" positions, duplicate reopens, hangs.

**Guard-rail:** after any ambiguous finality, re-check on-chain before concluding.
If it landed, finish the remaining steps (e.g. claim/close); if it reverted, retry.

### 2. Trusting the data API (Meteora indexer)
- Symptoms: garbage `pnlPctChange: -100%` on fresh deploy; stale position listings
  after a close; indexer lag on new positions.
- Caused: false SL on healthy positions, "reuse" of a just-closed ghost position,
  false funding negatives.

**Guard-rail:** verify via on-chain decoding (position account bin shares, balances,
reserve accounts). Never act on `pnlPct` or the API's per-position listing as the
decision input.

### 3. Verification too lenient -> false "success"
- `open_position` returned `ok=True` for opens that never confirmed on-chain.
- Caused: ghost deploys, `DEPLOY_MISSING`, armed positions that don't exist.

**Guard-rail:** a position is "opened" only if its account is confirmed on-chain.
If unconfirmed after retries -> report failure (caller retries/queues), never a
silent success.

### 4. Verification too strict -> false "failure" -> churn
- Funded positions treated as failed, triggers retry that opens duplicates.
- Caused: 4 duplicate positions in one pool.

**Guard-rail:** only treat as empty/failed what on-chain explicitly confirms.
Idempotent reopen: reuse an already-existing funded position instead of opening
another.

### 5. State loss / state inconsistency
- Strategy lost to `spot` default on rebalance.
- TP/SL/arm state never written -> positions left unprotected.
- Stale ghost entries accumulating in `state.json`.

**Guard-rail:** persist arm config (strategy/bins/TP/SL/rebalance) at arm time and
resolve it from stored state -> automation config -> safe default. Prune stale
entries with a grace window. Resolve strategy bid-ask-preserving.

### 6. Silent failures + config mismatches
- Reopen dropped with no queue; `pending_reopens` never set.
- TVL filter missing on some pool sources.

**Guard-rail:** every close-with-intended-reopen that can't reopen is requeued.
Apply the same filters/invariants (TVL, bin range) across ALL candidate paths and
validate at startup.

---

## Concrete guard-rails (checklist)

1. **On-chain confirmation** for open/close/reopen outcomes (decode position
   account shares). Not the API.
2. **Settle/grace guard** — no TP/SL/Rebalance on fresh or impossible PnL
   (90s warm-up; ignore |pct| >= 90%).
3. **Dead/stale exit** — close positions out-of-range >= N min in low-volatility
   coins; skip re-entering dead coins on rebalance.
4. **Idempotent reopen** — one position per pool; reuse funded position; never
   duplicate.
5. **Guaranteed recovery** — any ambiguous/failed action after a close is queued
   and retried (never silently dropped).
6. **Execution ledger** — record intent + outcome for every action; enables
   reconciliation and tracing.
7. **Reconciler / self-diagnosis** — periodically diff ledger + state vs on-chain;
   flag `DEPLOY_MISSING`, `DEPLOY_UNARMED`, `REOPEN_DROPPED`, `DUPLICATE_POSITION`;
   deduplicate findings (30 min cooldown, recent-only checks).
8. **Manual actions** wrapped in timeouts so nothing hangs ("preparing position").
9. **URL: uniform filters/invariants** across every code path.
10. **One regression test per fix** — never ship a fix without locking it down.

---

## Incident log

- BOT 4x duplicate positions: false-null verification + non-idempotent reopen retry.
- MARIO64/TOAD TP/SL "off": verification false-negative meant `_open` never wrote arm state.
- BOT false SL & PNL -31/-38: trusted API `pnlPct -100%` on fresh deploy.
- Lenny/MANLET closed-to-SOL no reopen: reopen dropped, no queue / stale-reuse ghost.
- Plumber 0-liquidity shell: remove_liquidity landed but poll timed out; claim/close skipped.
- RISK below TVL opened: TVL filter not applied to all source paths.
- Rebalance to spot instead of bidask: strategy defaulted to `spot` when state missing.
- Ghost DEPLOY_MISSING spam: lenient verification + reconciler re-flagging stale records.
- Open `InstructionErrorCustom(3007)` (ZeroLiquidity) on BOB-SOL: one-side deposit range is
  pinned at the active bin, so a fast price drop between fetch and sim/send leaves it
  unfillable. Active-bin refresh + fixed retry count was insufficient. Guard-rail: refresh
  active bin AND widen the range downward on each retry (clamped to initialized bin arrays),
  raise `max_active_bin_slippage`, and treat both 3007/6007 and 3004/6004 as retryable.
- Open `transaction did not confirm in time` after widening: a tx signed with a stale
  blockhash (fetched before a slow simulate) gets silently dropped before send. Guard-rail:
  re-sign with a fresh blockhash immediately before `send_raw_transaction`.
- Auto-rebalance fires once then never again: `used.rebal=True` was set permanently on the
  position, so a later price jump above range never re-triggered. Guard-rail: rebalance is
  repeatable — record `rebal_fired_at` and only suppress re-firing within a
  `REBALANCE_COOLDOWN_MIN` window; clear it when the user toggles rebalance back on.
- Rebalance not copying the closed setup: reopened positions got a fresh strategy/bins and a
  recomputed SOL amount. Guard-rail: `rebalance(amount_sol=...)` accepts the stored original
  amount; open + autofarm persist `last_amount_sol`; `_copy_protections_to` carries strategy,
  bins, capital, TP/SL/Price-SL and Rebalance so the reopened position is a faithful clone.
- Manual zap-out followed by an automatic rebalance: after a user closed a position, the
  position's armed state (rebalance=True) was still live, so the next scan saw the (not-yet-
  dropped) position out of range and fired REBALANCE on an already-closed position. Guard-rail:
  a manual zap-out marks the position `user_closed`; the monitor then skips rebalance/TP/SL and
  auto-arming for it.
- Rebalance "never fires" on a freshly-opened position: data API still reports pnl 100% and
  the settle guard (<90s) silent-skips it. Guard-rail: the fast price pass validates with the
  live ON-CHAIN price then runs rebalance DIRECTLY (`_check_pos(skip_guards=True)`), bypassing
  the stale-API PnL/settle guards.
- Rebalance reused a contingent funded position instead of re-centring: the open anti-duplicate
  guard (`_existing_pool_position`) made a rebalanced reopen "reuse" whatever position already
  existed in the pool, leaving a sticky old-range position. Guard-rail: rebalance passes
  `force_new=True` so it always opens a FRESH position at the current price; reuse is limited
  to normal autofarm/manual opens.
- Creator sniper (new feature): watch a target token-creator wallet; detect a "new buy" by the
  on-chain token balance delta (post - pre) for the target wallet, not by trusting any single
  DEX program ID. Note: the RPC `get_transaction` jsonParsed shape nests the status meta at
  `value.transaction.meta` (not `value.meta`). Jupiter swaps reuse `_jup_swap`. Auto mode is
  gated by the same dry-run flag as zap-out.
- False SL on a momentary PnL wick (Dinger/SOL): the data-API `pnlPctChange` spiked to -16% on a
  volatile wick and the bot zapped a healthy position that rebounded +49% within 5 minutes.
  Guard-rail: SL now requires N consecutive confirmations (SL_CONFIRM_SCANS) within a short
  window (SL_CONFIRM_WINDOW_SEC); a recovery resets the counter. The fast price pass also
  evaluates PnL-based SL/TP on a throttled cadence so confirmation is quick, not every-5-min.
  PLUS a final on-chain verification before closing: the monitor decodes the position + pool in
  ONE batched RPC (getMultipleAccounts) and only fires the SL when the active-bin move genuinely
  pits the position OTM; a disputed API mark refuses the close entirely (Dinger realized +18%
  because the API loss was wrong — the on-chain value was profit all along).
- Duplicate positions from a single open (LPC/SOL): the retry-widening loop grew the range beyond
  70 bins (bins + attempt*20), splitting one open into multiple positions/chunks. Guard-rail:
  `open_position` already caps bins at 70 and now the retry loop also keeps `retry_bins <= 70`
  (refreshing the active bin is the real ZeroLiquidity fix), so one open always creates exactly
  ONE position.
- REOPEN_DROPPED notification spam (BY6EndmC3d/HdVKGFUjok): a rebalance close+reopen that
  eventually lands still got flagged repeatedly because (a) the reconciler's dedup only checked
  already-stored findings, so 3 identical ledger records for one position produced 3 findings in
  a single pass, and (b) Check 2 flagged a queued reopen as dropped even when a later deploy
  record showed the pool reopened. Guard-rail: dedup within the batch (code+position+pool key),
  and REOPEN_DROPPED only fires when no later reopen/deploy record exists for the pool. Also
  record a `deploy` ledger entry when a queued reopen succeeds, and skip closed/user-closed
  positions in the fast price pass (the close->reopen->re-trigger loop).

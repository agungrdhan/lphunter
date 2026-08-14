"""AI Learning Engine — learned EV gating on candidate coins.

Learns from the bot's own closed positions (win/loss + realized PnL) and scores
new candidate coins before opening. When enabled (Settings toggle, default OFF),
candidates whose feature profile has historically been unprofitable are skipped.

Design:
- Every deployed position records a FEATURE SNAPSHOT (mint, age, tvl, vol, holders,
  strategy, bins, tp, sl, bin_step) in the execution ledger.
- When a position closes (SL/TP/rebalance), the learner updates its per-mint and
  per-feature outcome tables: {wins, losses, total_pnl}.
- On a new candidate, it computes a gated decision: allow/skip + confidence.
- The model persists in state.json so it improves across restarts.
"""

from __future__ import annotations

import logging
import time

from .store import Store

logger = logging.getLogger(__name__)

AI_KEY = "ai_learning"
MIN_SAMPLES = 5        # minimum outcomes before the gate becomes active
MIN_WINRATE_TO_ALLOW = 0.30  # below this per-profile win rate -> skip


class AILearningEngine:
    def __init__(self, store: Store):
        self.store = store

    # ---- persistence ----
    def enabled(self) -> bool:
        return bool(self.store and self.store.get("ai_learning_enabled", False))

    def set_enabled(self, value: bool) -> None:
        self.store.set("ai_learning_enabled", bool(value))

    def model(self) -> dict:
        return self.store.get(AI_KEY, {}) or {}

    def _save(self, model: dict) -> None:
        # bounded model size
        mints = model.get("mints", {})
        if len(mints) > 3000:
            # keep most recent by ts
            ordered = sorted(mints.items(), key=lambda kv: kv[1].get("last_ts", 0), reverse=True)
            model["mints"] = dict(ordered[:2000])
        self.store.set(AI_KEY, model)

    # ---- feature snapshot at open time ----
    def snapshot_features(self, pool: dict, mint: str, summ: dict | None,
                          volatility: float | None, strategy: str, bins: int,
                          tp, sl, bin_step: int) -> dict:
        """Capture the features that describe a deployed position."""
        now_h = time.time() / 3600.0
        created = (pool.get("created_at") or 0)
        age_ms = (time.time() * 1000) - created if created else 0
        return {
            "mint": mint,
            "age_h": round(age_ms / 3.6e6, 1),
            "tvl": float(pool.get("tvl") or 0),
            "volume_5m": float((summ or {}).get("volume_5m") or 0),
            "holders": int((summ or {}).get("holders") or 0),
            "volatility": round(volatility or 0, 2),
            "strategy": strategy,
            "bins": int(bins),
            "tp": float(tp) if tp else None,
            "sl": float(sl) if sl else None,
            "bin_step": int(bin_step),
        }

    # ---- record an outcome from a closed position ----
    def record_outcome(self, deploy_rec: dict, close_reason: str, pnl_usd: float) -> None:
        """Update the model with the outcome of a deployed+closed position."""
        feat = deploy_rec.get("features") or {}
        mint = feat.get("mint") or deploy_rec.get("mint")
        if not mint:
            return
        win = pnl_usd > 0
        model = self.model()
        mints = model.setdefault("mints", {})
        m = mints.setdefault(mint, {"wins": 0, "losses": 0, "pnl": 0.0, "trades": 0, "last_ts": 0})
        m["wins"] += 1 if win else 0
        m["losses"] += 1 if not win else 0
        m["pnl"] += pnl_usd
        m["trades"] += 1
        m["last_ts"] = int(time.time())
        self._save(model)

    # ---- gating decision for a candidate ----
    def evaluate(self, mint: str, features: dict | None = None,
                 candidates=None) -> dict:
        """Return {allow: bool, skip_reason: str, confidence: float, ev: float}.

        If the model has enough history for this mint or feature profile and it has
        been consistently unprofitable, returns allow=False (skip the coin).
        """
        model = self.model()
        mints = model.get("mints", {})
        m = mints.get(mint) or {}
        result: dict = {"allow": True, "skip_reason": "", "confidence": 0.0, "ev": 0.0, "n": 0}

        # Per-mint history
        if m.get("trades", 0) >= MIN_SAMPLES:
            winrate = m["wins"] / m["trades"]
            ev = m["pnl"] / m["trades"]
            result["n"] = m["trades"]
            result["ev"] = round(ev, 4)
            result["confidence"] = round(min(1.0, m["trades"] / 30.0), 2)
            if winrate < MIN_WINRATE_TO_ALLOW and ev <= 0:
                result["allow"] = False
                result["skip_reason"] = (
                    f"AI: this token historically loses ({winrate:.0%} win, "
                    f"avg {ev:+.4f} SOL over {m['trades']} trades)"
                )
                return result

        # Feature-profile fallback: if we lack per-mint data but have many closes
        # across similar profiles, use aggregate.
        if not result["n"]:
            agg = self._aggregate_by_features(features)
            if agg and agg["n"] >= MIN_SAMPLES:
                result["n"] = agg["n"]
                result["ev"] = round(agg["ev"], 4)
                result["confidence"] = round(min(1.0, agg["n"] / 40.0), 2)
                if agg["winrate"] < MIN_WINRATE_TO_ALLOW and agg["ev"] <= 0:
                    result["allow"] = False
                    result["skip_reason"] = (
                        f"AI: similar profiles historically lose ({agg['winrate']:.0%} "
                        f"win, avg {agg['ev']:+.4f} SOL over {agg['n']} closes)"
                    )
        return result

    def _aggregate_by_features(self, features: dict | None) -> dict | None:
        """Aggregate outcomes across closed positions with a similar profile.

        Uses the feature snapshots recorded in the ledger. If we have enough samples
        with matching strategy/volatility/tvl buckets, return aggregate win-rate/EV.
        """
        if not features:
            return None
        log = self.store.exec_log() or []
        closes = [r for r in log if r.get("type") == "zap" and r.get("features")]
        if len(closes) < MIN_SAMPLES:
            return None
        strat = features.get("strategy")
        vol = features.get("volatility")
        tvl = features.get("tvl")
        wins = losses = 0
        pnl = 0.0
        for c in closes:
            f = c.get("features") or {}
            if strat and f.get("strategy") != strat:
                continue
            if vol is not None and f.get("volatility") is not None and abs(f.get("volatility", 0) - vol) > 8:
                continue
            if tvl and f.get("tvl") and abs(f.get("tvl", 0) - tvl) / max(tvl, 1) > 0.5:
                continue
            p = (c.get("pnl_usd") or 0)
            if p > 0:
                wins += 1
            else:
                losses += 1
            pnl += p
        n = wins + losses
        if n < MIN_SAMPLES:
            return None
        return {"n": n, "winrate": wins / n, "ev": pnl / n}

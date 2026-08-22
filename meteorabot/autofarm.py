"""Auto-Farm: autonomous DLMM position manager.

Reads a user-configured automation profile from state and, on a schedule,
auto-opens SOL-side positions on qualifying pools, then arms TP/SL/rebalance.
Respects total budget, max open positions, and per-position budget.
"""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

from .api import MeteoraAPI
from .config import Settings
from .discovery import is_sol_meme_pool
from .gmgn import GmgnClient
from .store import Store
from .zapper import ZapOutExecutor

logger = logging.getLogger(__name__)

AUTOMATION_KEY = "automation"

DEFAULTS = {
    "enabled": False,
    "paused": False,
    "total_budget": 1.0,
    "max_positions": 2,
    "budget_per_position": 0.2,
    "strategy": "spot",
    "bins": 50,
    "sources": ["fresh"],
    "gmgn_vol_min": 50000.0,
    "tp": 15.0,
    "sl": 10.0,
    "rebalance": True,
}

SOL = "So11111111111111111111111111111111111111112"


class AutoFarm:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        api: MeteoraAPI,
        executor: ZapOutExecutor,
        gmgn: GmgnClient,
        notify=None,
    ):
        self.settings = settings
        self.store = store
        self.api = api
        self.executor = executor
        self.gmgn = gmgn
        self.notify = notify
        self.ai = None  # set externally from bot.py (AILearningEngine)
        self._stop = asyncio.Event()
        # Recently opened pool addresses -> timestamp. Guards against re-opening
        # the same pool while the data API indexer hasn't caught up yet.
        self._recent_pools: dict[str, float] = {}
        self._recent_window_sec = 60

    def config(self) -> dict:
        return {**DEFAULTS, **(self.store.get(AUTOMATION_KEY) or {})}

    def _excluded(self) -> frozenset:
        return frozenset(self.settings.exclude_token_mints or ())

    def save_config(self, cfg: dict) -> None:
        merged = {**DEFAULTS, **cfg}
        self.store.set(AUTOMATION_KEY, merged)

    def request_stop(self) -> None:
        self._stop.set()

    async def aclose(self) -> None:
        await self.gmgn.aclose()

    async def run_forever(self) -> None:
        interval = max(30, self.settings.automation_interval_sec)
        while not self._stop.is_set():
            if self._engine_on():
                try:
                    await self.scan_once()
                except Exception as exc:
                    logger.exception("autofarm scan failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def _engine_on(self) -> bool:
        return bool(self.store and (self.store.get("engine_enabled", True)))

    async def scan_once(self) -> None:
        cfg = self.config()
        if not cfg.get("enabled") or cfg.get("paused"):
            return
        positions, _, _ = await self.api.all_open_positions(
            self.settings.wallet_address
        )
        if len(positions) >= int(cfg.get("max_positions", 2)):
            return
        used = len(positions) * float(cfg.get("budget_per_position", 0.2))
        remaining = float(cfg.get("total_budget", 0)) - used
        per_pos = float(cfg.get("budget_per_position", 0.2))
        if per_pos <= 0 or per_pos > remaining:
            return

        cands = await self._candidates(cfg)
        # Never hold the same underlying token twice, even across different
        # pools/fee tiers. We only trade SOL-meme pairs, so the canonical token
        # is the non-SOL mint of each open position.
        open_addrs = {p.pool_address for p in positions}
        open_mints = {self._position_mint(p) for p in positions}
        now = time.time()
        recent = self._load_recent_pools(now)
        for pool in cands:
            addr = pool["address"]
            if addr in open_addrs:
                logger.info("skip %s: pool already has an open position", pool.get("name"))
                continue
            if addr in recent:
                logger.info("skip %s: opened recently, waiting for indexer", pool.get("name"))
                continue
            mint = self._pool_mint(pool)
            if mint is not None and mint in open_mints:
                logger.info(
                    "skip %s: %s already open in another pool", pool.get("name"), mint
                )
                continue
            try:
                await self._open(pool, cfg)
                self._record_open(addr)
            except Exception as exc:
                logger.warning("autofarm open %s failed: %s", pool.get("name"), exc)
            return  # one open per scan

    def _load_recent_pools(self, now: float) -> set[str]:
        stored = self.store.get("recent_pools") or {}
        if isinstance(stored, list):  # migrate old format
            stored = {a: now for a in stored}
        recent = {
            addr: ts
            for addr, ts in stored.items()
            if now - float(ts) < self._recent_window_sec
        }
        # prune expired entries (prefer a compact store without bloat)
        if len(recent) != len(stored):
            self.store.set("recent_pools", recent)
        self._recent_pools = dict(recent)
        return set(recent)

    def _record_open(self, addr: str) -> None:
        now = time.time()
        stored = self.store.get("recent_pools") or {}
        stored = {k: v for k, v in stored.items() if now - float(v) < self._recent_window_sec}
        stored[addr] = now
        self.store.set("recent_pools", stored)
        self._recent_pools[addr] = now

    @staticmethod
    def _pool_mint(pool: dict) -> str | None:
        """Non-SOL mint of a candidate pool dict (canonical pair identity)."""
        for side in ("token_x", "token_y"):
            m = (pool.get(side) or {}).get("address", "")
            if m and m != SOL:
                return m
        return None

    @staticmethod
    def _position_mint(pos) -> str | None:
        """Non-SOL mint of an open Position (canonical pair identity)."""
        for m in (getattr(pos, "token_x_mint", "") or "", getattr(pos, "token_y_mint", "") or ""):
            if m and m != SOL:
                return m
        return None

    async def _candidates(self, cfg: dict) -> list[dict]:
        sources = cfg.get("sources") or []
        gmgn_min = float(cfg.get("gmgn_vol_min", 50000))
        base = self.settings.data_api_base
        candidates: list[dict] = []
        seen: set[str] = set()
        async with httpx.AsyncClient(base_url=base, timeout=30) as h:
            if "best" in sources or "alert" in sources:
                j = (
                    await h.get(
                        "/pools",
                        params={
                            "page": 1,
                            "page_size": 100,
                            "sort_by": "volume_30m:desc",
                            "filter_by": "volume_5m>1",
                        },
                    )
                ).json()
                for p in (j.get("data") or []):
                    if (
                        is_sol_meme_pool(p, self._excluded())
                        and p.get("address") not in seen
                        and float(p.get("tvl") or 0)
                        >= self.settings.new_pool_tvl_threshold
                    ):
                        seen.add(p["address"])
                        candidates.append(p)
            if "fresh" in sources:
                now_ms = int(time.time() * 1000)
                fresh_ms = self.settings.new_pool_fresh_minutes * 60_000
                j = (
                    await h.get(
                        "/pools",
                        params={
                            "page": 1,
                            "page_size": 100,
                            "sort_by": "pool_created_at:desc",
                        },
                    )
                ).json()
                for p in (j.get("data") or []):
                    if (
                        is_sol_meme_pool(p, self._excluded())
                        and p.get("address") not in seen
                        and (now_ms - (p.get("created_at") or 0)) <= fresh_ms
                        and float(p.get("tvl") or 0)
                        >= self.settings.new_pool_tvl_threshold
                    ):
                        seen.add(p["address"])
                        candidates.append(p)

        # Group the flat pool list by canonical (non-SOL) token mint so we can
        # pick the best pool per token.
        by_mint: dict[str, dict] = {}
        for p in candidates:
            mint = self._pool_mint(p)
            if mint is None:
                continue
            if mint not in by_mint or (p.get("volume_30m") or 0) > (by_mint[mint].get("volume_30m") or 0):
                by_mint[mint] = p

        # Order tokens newest-first, then run safety + GMGN gates. Only tokens
        # that also have an eligible pool in the configured bin-step range make
        # it through; a token with no qualifying pool is skipped (checked later).
        ordered = sorted(by_mint.values(), key=lambda p: -(p.get("created_at") or 0))
        out: list[dict] = []
        mc_min = float(self.settings.auto_farm_mc_min)
        fee_min = float(self.settings.auto_farm_fee_sol_min)
        vol_min = float(self.settings.auto_farm_vol_min)
        for p in ordered:
            mint = self._pool_mint(p)
            summ = await self.gmgn.summary(mint) if mint else None
            if not summ:
                continue
            if (summ.get("volume_5m") or 0) < gmgn_min:
                continue
            if int(summ.get("score") or 0) < 50:
                continue
            if (summ.get("market_cap") or 0) < mc_min:
                continue
            if (summ.get("total_fee_sol") or 0) < fee_min:
                continue
            best = await self._best_pool_for_mint(mint)
            if best is None:
                logger.info(
                    "no pool in bin %s-%s for %s yet; will re-check later",
                    self.settings.pool_bin_min, self.settings.pool_bin_max, p.get("name"),
                )
                continue
            vol = await self._volatility(best.get("address"))
            if vol is not None and vol < vol_min:
                continue
            # AI learning gate (only when enabled in Settings).
            ai = self.ai
            if ai and ai.enabled():
                features = ai.snapshot_features(
                    best, mint, summ, vol,
                    cfg.get("strategy", "spot"), int(cfg.get("bins", 50) or 50),
                    cfg.get("tp"), cfg.get("sl"),
                    int((best.get("pool_config") or {}).get("bin_step") or 0),
                )
                decision = ai.evaluate(mint, features)
                if not decision["allow"]:
                    logger.info("AI learning: skip %s — %s", p.get("name"), decision.get("skip_reason"))
                    continue
                best["__ai_features"] = features
            out.append(best)
        return out[:5]

    async def _best_pool_for_mint(self, mint: str) -> dict | None:
        """Fetch all pools of a token and return the highest-24h-volume pool
        whose bin step is within [pool_bin_min, pool_bin_max].

        Tokens without any pool in that bin range are skipped (re-checked later).
        """
        bin_min = int(self.settings.pool_bin_min)
        bin_max = int(self.settings.pool_bin_max)
        pools: list[dict] = []
        try:
            async with httpx.AsyncClient(
                base_url=self.settings.data_api_base, timeout=30
            ) as h:
                # the token can be either side of the pair
                for side in ("token_x", "token_y"):
                    j = (
                        await h.get(
                            "/pools",
                            params={
                                "page": 1,
                                "page_size": 100,
                                "sort_by": "volume_24h:desc",
                                "filter_by": f"{side}={mint}",
                            },
                        )
                    ).json()
                    pools.extend(j.get("data") or [])
        except httpx.HTTPError as exc:
            logger.warning("pool fetch for %s failed: %s", mint, exc)
            return None

        seen = set()
        uniq: list[dict] = []
        for p in pools:
            if p.get("address") in seen:
                continue
            seen.add(p["address"])
            if is_sol_meme_pool(p, self._excluded()):
                uniq.append(p)
        eligible: list[dict] = []
        for p in uniq:
            step = int((p.get("pool_config") or {}).get("bin_step") or 0)
            if bin_min <= step <= bin_max:
                eligible.append(p)
        if not eligible:
            return None
        eligible.sort(
            key=lambda p: float((p.get("volume") or {}).get("24h") or 0), reverse=True
        )
        return eligible[0]

    async def _volatility(self, pool_addr: str) -> float | None:
        """Percent swing (max high / min low) over the last ~15 min. None if not enough data."""
        try:
            now = int(time.time())
            async with httpx.AsyncClient(
                base_url=self.settings.data_api_base, timeout=20
            ) as h:
                d = (
                    await h.get(
                        f"/pools/{pool_addr}/ohlcv",
                        params={
                            "timeframe": "5m",
                            "start_time": now - 15 * 60,
                            "end_time": now,
                        },
                    )
                ).json()
            candles = (d or {}).get("data") or []
            if len(candles) < 2:
                return None
            hi = max(float(c.get("high") or 0) for c in candles)
            lo = min(float(c.get("low") or 0) for c in candles)
            if lo <= 0:
                return None
            return (hi - lo) / lo * 100.0
        except Exception as exc:  # noqa: BLE001
            logger.warning("volatility fetch failed for %s: %s", pool_addr, exc)
            return None

    async def _open(self, pool: dict, cfg: dict) -> None:
        amount = float(cfg.get("budget_per_position", 0.2))
        strategy = cfg.get("strategy", "spot")
        bins = int(cfg.get("bins", 50) or 50)
        res = await self.executor.open_position(
            pool_address=pool["address"],
            amount_sol=amount,
            strategy=strategy,
            bins=bins,
        )
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "open failed")
        try:
            feat = pool.get("__ai_features")
            self.store.record_execution({
                "ts": int(time.time()),
                "type": "deploy",
                "reason": "autofarm",
                "position": (res.get("positions") or [res.get("position")] or [None])[0],
                "pool": pool["address"],
                "ok": True,
                "amount_sol": amount,
                "strategy": strategy,
                "bins": bins,
                "features": feat,
            })
        except Exception:
            logger.warning("execution ledger write failed", exc_info=True)
        for addr in (res.get("positions") or [res.get("position")]):
            if not addr:
                continue
            st = dict(self.store.positions_state().get(addr) or {})
            st["strategy"] = strategy
            st["bins"] = bins
            st["last_amount_sol"] = amount
            if cfg.get("tp") is not None:
                st["tp"] = float(cfg.get("tp"))
            if cfg.get("sl") is not None:
                st["sl"] = float(cfg.get("sl"))
            st["rebalance"] = bool(cfg.get("rebalance"))
            st["used"] = {}
            from .monitor import ARMED_AT_KEY

            st[ARMED_AT_KEY] = time.time()
            self.store.set_position_state(addr, st)
        if self.notify:
            await self.notify(
                self,
                "autofarm",
                {
                    "pool": pool,
                    "amount": amount,
                    "strategy": strategy,
                    "bins": bins,
                },
            )
        logger.info(
            "autofarm opened %s %s SOL %s/%s bins", pool.get("name"), amount, strategy, bins
        )
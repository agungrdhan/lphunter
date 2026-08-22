from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

import httpx

from .config import Settings
from .formatting import fmt_usd, html_bold, token_name
from .store import Store

logger = logging.getLogger(__name__)

Notifier = Callable[["DiscoveryScanner", str, dict], Awaitable[None]]

SEEN_KEY = "discovery_seen_pools"
VOLUME_KEY = "discovery_volume_alerts"
NEW_KEY = "discovery_new_pool_alerts"

SOL_MINT = "So11111111111111111111111111111111111111112"
EXCLUDE_QUOTES = {"USDC", "USDT", "USD1", "HYPE", "BTC", "CBBTC", "XST"}


def is_sol_meme_pool(pool: dict, excluded_mints=frozenset()) -> bool:
    """True if the pool pairs against SOL and the counterpart isn't on the exclusion list."""
    tx = pool.get("token_x") or {}
    ty = pool.get("token_y") or {}
    tx_mint, ty_mint = tx.get("address", ""), ty.get("address", "")
    tx_sym, ty_sym = (tx.get("symbol") or "").upper(), (ty.get("symbol") or "").upper()
    if tx_mint != SOL_MINT and ty_mint != SOL_MINT:
        return False
    if tx_sym in EXCLUDE_QUOTES or ty_sym in EXCLUDE_QUOTES:
        return False
    if tx_mint in excluded_mints or ty_mint in excluded_mints:
        return False
    return True


def swing_percent(candles) -> float | None:
    """Volatility % over a set of OHLCV candles: (max high - min low)/min low. None if insufficient."""
    if not isinstance(candles, list) or len(candles) < 2:
        return None
    hi = lo = None
    for c in candles:
        try:
            h = float(c.get("high") or 0)
            l = float(c.get("low") or 0)
        except (TypeError, ValueError):
            continue
        if h <= 0 or l <= 0:
            continue
        hi = h if hi is None else max(hi, h)
        lo = l if lo is None else min(lo, l)
    if hi is None or lo is None or lo <= 0:
        return None
    return (hi - lo) / lo * 100.0


class DiscoveryScanner:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        notify: Notifier | None = None,
        http=None,
        gmgn=None,
    ):
        self.settings = settings
        self.store = store
        self.notify = notify
        self.gmgn = gmgn
        self._http = http or httpx.AsyncClient(
            base_url=settings.data_api_base, timeout=30
        )
        self._stop = asyncio.Event()

    async def aclose(self) -> None:
        try:
            await self._http.aclose()
        except Exception:
            pass
        if self.gmgn is not None:
            try:
                await self.gmgn.aclose()
            except Exception:
                pass

    def request_stop(self) -> None:
        self._stop.set()

    async def _get(self, path: str, params: dict | None = None) -> dict:
        resp = await self._http.get(path, params=params)
        resp.raise_for_status()
        return resp.json()

    async def run_forever(self) -> None:
        interval = max(15, self.settings.discovery_interval_sec)
        bootstrap = True
        while not self._stop.is_set():
            if self._engine_on():
                try:
                    bootstrap = await self._cycle(bootstrap)
                except Exception as exc:
                    logger.exception("discovery cycle failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def _engine_on(self) -> bool:
        return bool(self.store and (self.store.get("engine_enabled", True)))

    async def _cycle(self, bootstrap: bool) -> bool:
        await self._check_new_pools(bootstrap)
        await self._check_volume()
        return False

    def _excluded(self) -> frozenset:
        return frozenset(self.settings.exclude_token_mints or ())

    async def _check_new_pools(self, bootstrap: bool) -> None:
        threshold = self.settings.new_pool_tvl_threshold
        fresh_ms = self.settings.new_pool_fresh_minutes * 60_000
        now_ms = int(time.time() * 1000)
        seen = set(self.store.get(SEEN_KEY, []) or [])
        try:
            data = await self._get(
                "/pools",
                {
                    "page": 1,
                    "page_size": 1000,
                    "sort_by": "pool_created_at:desc",
                },
            )
        except httpx.HTTPError as exc:
            logger.warning("new pools fetch failed: %s", exc)
            return

        pools = data.get("data") or []
        for pool in pools:
            addr = pool.get("address")
            if addr is not None:
                seen.add(addr)
        self.store.set(SEEN_KEY, sorted(seen)[-5000:])

        # Alert a pool the moment it is fresh, SOL-meme and TVL >= threshold —
        # even if it was seen earlier below the threshold (e.g. grew within 2h).
        alerted_raw = self.store.get(NEW_KEY) or {}
        if isinstance(alerted_raw, list):  # migrate old format
            alerted_raw = {a: 0 for a in alerted_raw}
        alerted = {
            k: v for k, v in alerted_raw.items() if now_ms - v < fresh_ms * 2
        }
        if bootstrap:
            for pool in pools:
                addr = pool.get("address")
                if (
                    addr
                    and (now_ms - (pool.get("created_at") or 0)) <= fresh_ms
                    and float(pool.get("tvl") or 0) >= threshold
                    and is_sol_meme_pool(pool, self._excluded())
                ):
                    alerted[addr] = now_ms
            self.store.set(NEW_KEY, alerted)
            logger.info("discovery warm-up: recorded %d pools", len(seen))
            return

        candidates = [
            pool
            for pool in pools
            if (now_ms - (pool.get("created_at") or 0)) <= fresh_ms
            and float(pool.get("tvl") or 0) >= threshold
            and is_sol_meme_pool(pool, self._excluded())
        ]

        fresh_alerts: list[dict] = []
        for pool in candidates:
            addr = pool["address"]
            if addr in alerted:
                continue
            alerted[addr] = now_ms
            fresh_alerts.append(pool)
            logger.info(
                "new pool hit TVL: %s tvl=%s age=%dmin",
                pool.get("name"),
                pool.get("tvl"),
                (now_ms - (pool.get("created_at") or now_ms)) // 60000,
            )
        self.store.set(NEW_KEY, alerted)

        for pool in fresh_alerts:
            if self.notify:
                await self.notify(self, "new_pool", {"pool": pool})

    async def _check_volume(self) -> None:
        avg_per_min = self.settings.volume_avg_per_min
        threshold = self.settings.volume_5m_threshold
        top_n = self.settings.volume_alert_top_n
        cooldown_s = self.settings.volume_alert_cooldown_minutes * 60
        gmgn_min = self.settings.volume_gmgn_5m_min
        now = int(time.time())
        alerted = {
            k: v for k, v in self.store.get(VOLUME_KEY, {}).items() if now - v < cooldown_s
        }

        # The GMGN 5m-volume min is a hard filter for this alert: without GMGN we
        # cannot verify it, so keep the notification silent (no data, no alert).
        if self.gmgn is None or not self.gmgn.enabled:
            logger.info(
                "volume alert skipped: GMGN not enabled (needed for GMGN 5m vol > %s)",
                gmgn_min,
            )
            return

        try:
            data = await self._get(
                "/pools",
                {
                    "page": 1,
                    "page_size": 250,
                    "filter_by": f"volume_5m>{threshold:g}",
                },
            )
        except httpx.HTTPError as exc:
            logger.warning("volume fetch failed: %s", exc)
            return

        pools = data.get("data") or []
        pools = [p for p in pools if is_sol_meme_pool(p, self._excluded())]
        candidates = [
            p for p in pools if p.get("address") and p["address"] not in alerted
        ][: top_n * 6]

        volumes = await asyncio.gather(
            *(self._volume5m(p.get("address")) for p in candidates)
        )
        hits: list[dict] = []
        vol_min = float(self.settings.feeds_vol_min)
        for pool, v in zip(candidates, volumes):
            if v is None:
                continue
            pvol, swing = v
            if pvol < threshold:
                continue
            if swing is not None and swing < vol_min:
                continue
            hits.append({**pool, "volume_5m": pvol, "swing": swing})
        hits.sort(key=lambda p: p["volume_5m"], reverse=True)

        # GMGN 5m-volume gate: only pools whose live GMGN 5m volume exceeds the
        # configured minimum qualify, otherwise the alert stays silent.
        gvols = await asyncio.gather(
            *(
                self._gmgn_vol5((p.get("token_x") or {}).get("address", ""))
                for p in hits
            )
        )
        gated = [
            {**p, "gmgn_vol5": gv}
            for p, gv in zip(hits, gvols)
            if gv > gmgn_min
        ]
        gated.sort(key=lambda p: p["volume_5m"], reverse=True)
        gated = gated[:top_n]
        if not gated:
            return

        for pool in gated:
            alerted[pool["address"]] = now
        self.store.set(VOLUME_KEY, alerted)

        if self.notify:
            await self.notify(
                self,
                "volume_alert",
                {
                    "pools": gated,
                    "threshold": avg_per_min,
                    "gmgn_threshold": gmgn_min,
                },
            )

    async def _gmgn_vol5(self, mint: str) -> float:
        """Live GMGN 5m volume (USD) for a token mint; 0.0 if unavailable."""
        if not mint:
            return 0.0
        try:
            info = await self.gmgn.token_info(mint)
        except Exception:  # noqa: BLE001
            return 0.0
        if not info:
            return 0.0
        return self.gmgn._num((info.get("price") or {}), "volume_5m")

    async def _volume5m(self, address: str):
        end = int(time.time())
        try:
            data = await self._get(
                f"/pools/{address}/ohlcv",
                {
                    "timeframe": "5m",
                    "start_time": end - 15 * 60,
                    "end_time": end,
                },
            )
        except httpx.HTTPError as exc:
            logger.debug("ohlcv failed for %s: %s", address, exc)
            return None
        candles = data.get("data") or []
        if not candles:
            return (0.0, None)
        return (float(candles[-1].get("volume") or 0), swing_percent(candles))


def format_volume_alert(payload: dict) -> str:
    avg = float(payload.get("threshold", 0))
    gmgn_thr = float(payload.get("gmgn_threshold") or 0)
    title = f"📈 High volume alert — avg volume > {fmt_usd(avg)}/min over last 5m"
    if gmgn_thr:
        title += f" · 🔥 GMGN 5m vol > {fmt_usd(gmgn_thr)}"
    pools = payload.get("pools", [])
    lines = [html_bold(title), ""]
    for i, pool in enumerate(pools, start=1):
        name = pool.get("name") or token_name(pool.get("address", ""))
        vol = float(pool.get("volume_5m") or 0)
        tvl = float(pool.get("tvl") or 0)
        lines.append(f"{i}. {name} — {fmt_usd(vol / 5.0)}/min (5m {fmt_usd(vol)}, TVL {fmt_usd(tvl)})")
        swing = pool.get("swing")
        if swing is not None:
            v = float(swing)
            tag = "🚀" if v >= 20 else ("🔥" if v >= 10 else ("⚡" if v >= 5 else "↕️"))
            lines.append(f"   Volatility (5m): <b>{tag} {v:.1f}%</b>")
        gvol = float(pool.get("gmgn_vol5") or 0)
        if gvol > 0:
            lines.append(f"   🔥 GMGN 5m Vol {fmt_usd(gvol)}")
        lines.append(f"   {token_name(pool.get('address', ''))}")
    return "\n".join(lines)


def format_new_pool_alert(payload: dict) -> str:
    pool = payload.get("pool", {})
    name = pool.get("name") or token_name(pool.get("address", ""))
    tvl = float(pool.get("tvl") or 0)
    created = float(pool.get("created_at") or 0) / 1000
    age_min = max(0, (int(time.time()) - int(created)) // 60)
    lines = [
        html_bold(f"🆕 New DLMM pool — {name}"),
        f"💧 TVL: {fmt_usd(tvl)}",
        f"🕒 Created ~{age_min} min ago",
        f"🧩 {token_name(pool.get('address', ''))}",
    ]
    return "\n".join(lines)
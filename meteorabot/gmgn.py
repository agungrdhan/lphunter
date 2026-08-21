"""GMGN OpenAPI integration (market/token data).

GMGN's data endpoints (`/v1/token/info`, `/v1/token/security`,
`/v1/market/token_top_holders`) use simple "exist" auth: an `X-APIKEY` header plus
`timestamp` + `client_id` query params. No private-key signing is required for these.

Produces a 0-100 "quality score" (higher = safer) and a Telegram audit card.
Degrades gracefully: if GMGN is not configured/unreachable, functions return None so
the rest of the bot keeps working.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

import httpx

logger = logging.getLogger(__name__)


class GmgnClient:
    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        timeout: float = 8.0,
        min_interval: float = 1.05,
        cache_ttl: float = 300.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.min_interval = min_interval
        self.cache_ttl = cache_ttl
        self._http: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._cache: dict[str, tuple[float, dict]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def _headers(self) -> dict:
        return {
            "X-APIKEY": self.api_key,
            "Content-Type": "application/json",
            "User-Agent": "opencode-dlmm-bot/1.0",
        }

    def _auth(self) -> dict:
        return {
            "timestamp": int(time.time()),
            "client_id": str(uuid.uuid4()),
        }

    async def _get(self, path: str, params: dict) -> dict | None:
        if not self.enabled:
            return None
        key = f"{path}:{params.get('address', '')}"
        async with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()
            try:
                if self._http is None:
                    self._http = httpx.AsyncClient(
                        base_url=self.base_url, timeout=self.timeout
                    )
                q = {**params, **self._auth()}
                resp = await self._http.get(path, params=q, headers=self._headers())
                resp.raise_for_status()
                payload = resp.json()
                data = payload.get("data")
                if data:
                    self._cache[key] = (time.time() + self.cache_ttl, data)
                return data
            except Exception as exc:  # noqa: BLE001
                logger.warning("GMGN GET %s failed: %s", path, exc)
                return None

    async def token_info(self, mint: str) -> dict | None:
        return await self._get("/v1/token/info", {"chain": "sol", "address": mint})

    async def token_security(self, mint: str) -> dict | None:
        return await self._get("/v1/token/security", {"chain": "sol", "address": mint})

    async def audit(self, mint: str) -> dict | None:
        """Return a merged info+security dict, or None if GMGN unavailable."""
        info = await self.token_info(mint)
        sec = await self.token_security(mint)
        if not info and not sec:
            return None
        merged = {}
        merged.update(sec or {})
        merged.update(info or {})
        return merged

    async def score_sec(self, mint: str) -> int | None:
        """Lightweight score using only the security endpoint (1 request)."""
        sec = await self.token_security(mint)
        if not sec:
            return None
        return self.quality_score(sec)

    async def summary(self, mint: str) -> dict | None:
        """Cached {score, volume_5m, holders, market_cap, supply, total_fee_sol} for a token."""
        data = await self.audit(mint)
        if not data:
            return None
        price = data.get("price") or {}
        tok_price = self._num(price, "price")
        supply = self._num(data, "circulating_supply", "total_supply")
        mcap = supply * tok_price if supply > 0 and tok_price > 0 else 0.0
        # GMGN total_fee is already denominated in the quote token (SOL for SOL memes)
        fee_sol = self._num(data, "total_fee")
        return {
            "score": self.quality_score(data),
            "volume_5m": self._num(price, "volume_5m"),
            "holders": self._num(data, "holders", "holder_count"),
            "market_cap": mcap,
            "supply": supply,
            "total_fee_sol": fee_sol,
        }

    @staticmethod
    def _num(d: dict, *keys) -> float:
        for k in keys:
            v = d.get(k)
            if v in (None, ""):
                continue
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
        return 0.0

    def _norm_pct(self, v: float) -> float:
        """GMGN sometimes returns a 0-1 fraction, sometimes 0-100. Normalize to 0-100."""
        if v <= 1.0:
            return v * 100.0
        return v

    def quality_score(self, info: dict) -> int:
        score = 60.0
        top10 = self._num(info, "top_10_holder_rate", "top10_holder_rate")
        if top10 > 0:
            top10 = self._norm_pct(top10)
            if top10 > 80:
                score -= 30
            elif top10 > 60:
                score -= 20
            elif top10 > 40:
                score -= 10
        bundled = self._num(info, "bundled_percent", "bundling_rate")
        if bundled > 0:
            score -= min(30.0, self._norm_pct(bundled))
        if info.get("renounced_mint") is False or info.get("mint_authority"):
            score -= 15
        if info.get("renounced_freeze_account") is False or info.get("freeze_authority"):
            score -= 10
        if info.get("is_blacklist") is True or info.get("blacklist") in (1, 2):
            score -= 30
        if info.get("is_honeypot") is True or info.get("honeypot"):
            score -= 60
        holders = self._num(info, "holders", "holder_count")
        if holders > 0 and holders < 300:
            score -= 10
        burn = info.get("burn_status") == "burn" or self._num(info, "burn_ratio") >= 0.99
        if burn:
            score += 10
        if (info.get("lock_summary") or {}).get("is_locked"):
            score += 5
        return max(0, min(100, int(round(score))))

    def format_audit(self, mint: str, info: dict | None) -> str:
        if not info:
            return (
                f"🛡️ <b>Token Audit</b> — GMGN not configured/available"
                f" (set GMGN_API_KEY) · `{mint[:12]}...`"
            )
        score = self.quality_score(info)
        label = (
            "✅ On-chain looks OK"
            if score >= 60
            else ("⚠️ Proceed with caution" if score >= 40 else "❌ HIGH RISK")
        )
        lines = [f"🛡️ <b>Token Audit</b> ({score}/100) — {label}"]
        top10 = self._num(info, "top_10_holder_rate", "top10_holder_rate")
        if top10:
            top10 = self._norm_pct(top10)
            lines.append(f"• Top-10 holders: <b>{top10:.1f}%</b>{' ⚠️' if top10 > 35 else ''}")
        holders = self._num(info, "holders", "holder_count")
        if holders:
            lines.append(f"• Holders: <b>{int(holders):,}</b>")
        ren = info.get("renounced_mint")
        lines.append(
            "• Mint authority: <b>{}</b>".format("renounced ✅" if ren is True else ("present ⚠️" if ren is False else "n/a"))
        )
        if info.get("is_honeypot") is True or info.get("honeypot"):
            lines.append("• ❌ Honeypot flagged")
        if info.get("is_blacklist") is True or info.get("blacklist") in (1, 2):
            lines.append("• ⚠️ Blacklist flagged")
        if info.get("burn_status") == "burn" or self._num(info, "burn_ratio") >= 0.99:
            lines.append("• LP burned ✅")
        if (info.get("lock_summary") or {}).get("is_locked"):
            lines.append("• Liquidity locked ✅")
        creator = info.get("creator") or info.get("creator_address")
        if creator:
            lines.append(f"• Creator: `{str(creator)[:12]}...`")
        return "\n".join(lines)

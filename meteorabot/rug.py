"""Rug-risk guard: periodically checks held-position tokens via GMGN and alerts
on honeypot/blacklist flags, a low/falling quality score, or a sharp holder drop —
so you can exit before the SL triggers.
"""

from __future__ import annotations

import asyncio
import logging

from .api import MeteoraAPI
from .config import Settings
from .gmgn import GmgnClient
from .store import Store

logger = logging.getLogger(__name__)

RUG_KEY = "rug"


class RugGuard:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        api: MeteoraAPI,
        gmgn: GmgnClient,
        notify=None,
    ):
        self.settings = settings
        self.store = store
        self.api = api
        self.gmgn = gmgn
        self.notify = notify
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        self._stop.set()

    async def aclose(self) -> None:
        await self.gmgn.aclose()

    async def run_forever(self) -> None:
        interval = max(30, self.settings.rug_check_interval_sec)
        while not self._stop.is_set():
            try:
                await self.scan_once()
            except Exception as exc:
                logger.exception("rug scan failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def scan_once(self) -> None:
        if not self.gmgn.enabled:
            return
        positions, _, _ = await self.api.all_open_positions(
            self.settings.wallet_address
        )
        by_mint: dict[str, list[str]] = {}
        for pos in positions:
            if pos.token_x_mint:
                by_mint.setdefault(pos.token_x_mint, []).append(pos.position_address)
        if not by_mint:
            return

        state = self.store.get(RUG_KEY) or {}
        for mint, addrs in by_mint.items():
            try:
                await self._check_token(mint, addrs, state)
            except Exception as exc:
                logger.warning("rug check %s failed: %s", mint, exc)
        self.store.set(RUG_KEY, state)

    async def _check_token(self, mint: str, addrs: list[str], state: dict) -> None:
        sec = await self.gmgn.token_security(mint)
        info = await self.gmgn.token_info(mint)
        if not sec and not info:
            return
        merged = {}
        merged.update(sec or {})
        merged.update(info or {})

        score = self.gmgn.quality_score(merged)
        holders = self.gmgn._num(merged, "holders", "holder_count")
        prev = state.get(mint) or {}
        prev_holders = prev.get("holders") or 0

        flags: list[str] = []
        if merged.get("is_honeypot") is True or merged.get("honeypot"):
            flags.append("Honeypot detected")
        if merged.get("is_blacklist") is True or merged.get("blacklist") in (1, 2):
            flags.append("Blacklist flagged")
        if score < self.settings.rug_score_threshold:
            flags.append(f"Score fell to {score}/100")
        if (
            holders
            and prev_holders
            and prev_holders > 0
            and (prev_holders - holders) / prev_holders * 100
            >= self.settings.rug_holders_drop_pct
        ):
            drop = (prev_holders - holders) / prev_holders * 100
            flags.append(f"Holders -{drop:.0f}% ({int(prev_holders):,}→{int(holders):,})")

        notified = prev.get("notified") or []
        new = [f for f in flags if f not in notified]
        if new and self.notify:
            await self.notify(
                self,
                "rug",
                {
                    "mint": mint,
                    "addresses": addrs,
                    "score": score,
                    "holders": holders,
                    "flags": new,
                },
            )
            state[mint] = {
                "score": score,
                "holders": holders,
                "notified": notified + new,
            }
        elif not new:
            state[mint] = {
                "score": score,
                "holders": holders,
                "notified": [] if not flags else notified,
            }

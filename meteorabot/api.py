from __future__ import annotations

import logging
from typing import Optional

import httpx

from .models import PoolSummary, Position

logger = logging.getLogger(__name__)

DEFAULT_BASE = "https://dlmm.datapi.meteora.ag"


class MeteoraAPI:
    def __init__(self, base_url: str = DEFAULT_BASE, timeout: float = 20.0):
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: dict | None = None) -> dict:
        resp = await self._client.get(path, params=params)
        resp.raise_for_status()
        return resp.json()

    async def open_portfolio(self, user: str) -> tuple[list[PoolSummary], dict | None]:
        data = await self._get(
            "/portfolio/open",
            {"user": user, "page": 1, "page_size": 50, "sort_by": "current_balances"},
        )
        pools = [PoolSummary.from_portfolio_item(p) for p in data.get("pools", [])]
        return pools, data.get("total")

    async def open_positions_for_pool(
        self,
        pool_address: str,
        user: str,
        token_x: str = "",
        token_y: str = "",
        token_x_mint: str = "",
        token_y_mint: str = "",
    ) -> list[Position]:
        data = await self._get(
            "/positions/{}/pnl".format(pool_address),
            {"user": user, "status": "open", "page": 1, "page_size": 100},
        )
        positions = [
            Position.from_pnl_response(
                p,
                pool_address,
                token_x or "",
                token_y or "",
                token_x_mint,
                token_y_mint,
            )
            for p in data.get("positions", [])
        ]
        return positions

    async def all_open_positions(
        self, user: str
    ) -> tuple[list[Position], list[PoolSummary], dict | None]:
        pools, total = await self.open_portfolio(user)
        positions: list[Position] = []
        for pool in pools:
            try:
                positions.extend(
                    await self.open_positions_for_pool(
                        pool.pool_address,
                        user,
                        pool.token_x,
                        pool.token_y,
                        pool.token_x_mint,
                        pool.token_y_mint,
                    )
                )
            except httpx.HTTPError as exc:
                logger.warning("pool %s failed: %s", pool.pool_address, exc)
        return positions, pools, total


def build_client(base_url: str = DEFAULT_BASE) -> MeteoraAPI:
    return MeteoraAPI(base_url=base_url)
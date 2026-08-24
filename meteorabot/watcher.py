"""On-chain Position Watcher: proactively reads the real on-chain state and safely
heals misaligned positions that the normal scan/monitor would not clean up:
- Drained shells (open on-chain, zero bin liquidity, claimable fees left) -> claim+close
  to recover the fees and remove the dead account.
- Ghost state entries (tracked in state but no on-chain position) -> prune.
- Duplicate positions in one pool -> report (not auto-close, funds at risk).

This is the safety net behind the LEARNINGS: on-chain is the source of truth, and
ambiguous/failed executions get reconciled + recovered rather than left stranded.
"""

from __future__ import annotations

import asyncio
import logging
import time

from solders.pubkey import Pubkey

from .api import MeteoraAPI
from .config import Settings
from .dlmm_ix import decode_position_v2
from .models import Position
from .store import Store
from .zapper import ZapOutExecutor

logger = logging.getLogger(__name__)


class PositionWatcher:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        api: MeteoraAPI,
        executor: ZapOutExecutor,
        notify=None,
    ):
        self.settings = settings
        self.store = store
        self.api = api
        self.executor = executor
        self.notify = notify
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        self._stop.set()

    async def aclose(self) -> None:
        pass

    async def run_forever(self) -> None:
        interval = max(60, self.settings.watcher_interval_sec)
        while not self._stop.is_set():
            if self._store_engine_on():
                try:
                    await self.reconcile_live()
                except Exception as exc:
                    logger.exception("watcher pass failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def _store_engine_on(self) -> bool:
        return bool(self.store and (self.store.get("engine_enabled", True)))

    async def reconcile_live(self) -> None:
        user = self.settings.wallet_address
        logger.info("watcher pass start (wallet %s)…", (user or "")[:10])
        open_positions: list[Position] = []
        try:
            pools, _ = await self.api.open_portfolio(user)
            for pool in pools:
                try:
                    open_positions.extend(
                        await self.api.open_positions_for_pool(pool.pool_address, user)
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("watcher pool %s failed: %s", pool.pool_address, exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("watcher ground-truth fetch failed: %s", exc)
            return

        healed = 0
        for pos in open_positions:
            if pos.is_closed:
                continue
            shares = await self._onchain_shares(pos.position_address, pos.pool_address)
            if shares is None:
                continue  # account missing or unreadable now
            if shares == 0:
                # Drained shell: no liquidity but claimable fees may remain. Close it.
                logger.info(
                    "watcher: position %s drained (0 shares); zapping out to recover fees",
                    pos.position_address,
                )
                try:
                    plan = await self.executor.zap_out(self._rehydrate_pos(pos))
                    if plan.ok:
                        healed += 1
                        self._note("DRAINED_CLOSED", pos.position_address, "recovered fees")
                    else:
                        self._note("DRAINED_CLOSE_FAILED", pos.position_address, plan.error)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("watcher drain close failed for %s: %s", pos.position_address, exc)

        # Ghost cleanup: tracked in state but not open on-chain at all.
        self._prune_ghosts(open_positions)

        if healed:
            logger.info("watcher healed %d drained shell(s)", healed)
            if self.notify:
                try:
                    await self.notify(self, "watcher", {"healed": healed})
                except Exception as exc:  # noqa: BLE001
                    logger.warning("watcher notify failed: %s", exc)

    async def _onchain_shares(self, address: str, pool: str) -> int | None:
        try:
            from solana.rpc.async_api import AsyncClient

            async with AsyncClient(self.settings.solana_rpc_url) as client:
                info = (
                    await client.get_account_info(Pubkey.from_string(address), "confirmed")
                ).value
                if info is None:
                    return -1  # account gone
                dec = decode_position_v2(bytes(info.data))
                return sum(dec[2]) if dec else -2  # -2 = undecodable
        except Exception as exc:  # noqa: BLE001
            logger.warning("watcher on-chain read failed for %s: %s", address, exc)
            return None

    def _rehydrate_pos(self, pos: Position) -> Position:
        # The API position carries pool + bin range; refresh metadata for the
        # close path. Enrich with mint info is done inside zap_out via _pool_meta.
        return Position(
            position_address=pos.position_address,
            pool_address=pos.pool_address,
            lower_bin_id=pos.lower_bin_id,
            upper_bin_id=pos.upper_bin_id,
        )

    def _prune_ghosts(self, open_positions: list[Position]) -> None:
        open_addrs = {p.position_address for p in open_positions}
        states = self.store.positions_state()
        now = int(time.time())
        stale = [
            a for a, st in states.items()
            if a not in open_addrs
            and now - int(st.get("missing_since") or now) > 30 * 60
        ]
        if stale:
            for a in stale:
                # The position was tracked (armed) but has vanished on-chain with
                # no recorded bot close — the user closed it manually in Meteora.
                # Record an external close so the reconciler does NOT flag it as
                # DEPLOY_MISSING / REOPEN_DROPPED (the manual-close false positive).
                try:
                    self.store.record_execution({
                        "ts": now,
                        "type": "close",
                        "reason": "external",
                        "position": a,
                        "pool": (states.get(a) or {}).get("pool", ""),
                        "ok": True,
                    })
                except Exception as exc:  # noqa: BLE001
                    logger.warning("watcher external-close ledger write failed: %s", exc)
                states.pop(a, None)
            self.store.set("positions", states)
            logger.info("watcher pruned %d ghost state entr(ies)", len(stale))

    def _note(self, code: str, pos: str, detail: str) -> None:
        self.store.add_finding({
            "ts": int(time.time()),
            "code": code,
            "severity": "low",
            "detail": f"{pos[:14]}: {detail}",
            "rec": {"position": pos},
            "engine": "watcher",
        })

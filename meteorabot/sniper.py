"""Creator Sniper: watch a target wallet for token deployments and buys.

The target is a pump.fun-style token creator who launches new tokens. When they
launch a token and first buy it, we want to be notified ("New Buy") and optionally
auto-buy + auto-sell on a short hold / TP / SL.

Design (kept simple + safe):
  - We poll the target wallet's signatures via RPC (getSignaturesForAddress).
  - We decode each transaction and look for a "new token buy" — a token mint that
    appears for the first time (freshly deployed) and is being bought by the
    target (they acquire a new holding that didn't exist before).
  - MANUAL mode: emit a "sniper_new_buy" notification; the user taps a Buy button.
  - AUTO mode: buy automatically (fixed SNIPER_BUY_SOL), then manage the holding:
    sell at hold-time, TP, or SL (whichever lands first).
  - Persist currently-held snipe positions in the store so a restart doesn't lose
    the TP/SL/hold bookkeeping.

The heavy lifting (real swap execution) reuses ZapOutExecutor's existing Jupiter
helpers.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

from solders.pubkey import Pubkey
from solana.rpc.async_api import AsyncClient

from .config import Settings
from .store import Store

logger = logging.getLogger(__name__)

Notifier = Callable[["CreatorSniper", str, dict], Awaitable[None]]

SOL_MINT = "So11111111111111111111111111111111111111112"
MEME_DEX_PROGRAMS = {
    # pump.fun / pump AMM / meteora / raydium use many program IDs; the real
    # signal we rely on is the on-chain balance delta of the watched wallet, so we
    # keep a broad allow-list and let the delta decide what counts as a 'buy'.
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",  # Pump Fun (launch / buy / sell)
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",  # PumpSwap AMM
}

SNIPER_HOLD_KEY = "sniper_positions"
SNIPER_CFG_KEY = "sniper_config"

SNIPER_DEFAULTS = {
    "mode": "manual",
    "buy_sol": 0.2,
    "hold_sec": 7,
    "tp_pct": 15.0,
    "sl_pct": 10.0,
}


class ZapOutExecutorLike:
    """Duck-typed for the minimal execution surface the sniper needs."""

    async def sniper_buy(self, mint: str, amount_sol: float) -> dict:
        raise NotImplementedError

    async def sniper_sell(self, mint: str) -> dict:
        raise NotImplementedError


class CreatorSniper:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        notify: Notifier | None = None,
        executor: ZapOutExecutorLike | None = None,
    ):
        self.settings = settings
        self.store = store
        self.notify = notify
        self.executor = executor
        self._stop = asyncio.Event()
        self._last_sig: str | None = self.store.get("sniper_last_sig") or None
        self._seen_mints: set[str] = set((self.store.get("sniper_seen_mints") or []))
        self._held: dict[str, dict] = dict(self.store.get(SNIPER_HOLD_KEY) or {})

    def request_stop(self) -> None:
        self._stop.set()

    async def aclose(self) -> None:
        pass

    def config(self) -> dict:
        return {
            **SNIPER_DEFAULTS,
            **(self.store.get(SNIPER_CFG_KEY) or {}),
        }

    def save_config(self, cfg: dict) -> None:
        merged = {**SNIPER_DEFAULTS, **cfg}
        self.store.set(SNIPER_CFG_KEY, merged)

    def _enabled(self) -> bool:
        return bool(self.settings.sniper_enabled and self.settings.sniper_target_wallet)

    def _mode(self) -> str:
        return (self.config().get("mode") or "manual").lower()

    async def run_forever(self) -> None:
        poll = max(1, self.settings.sniper_poll_sec)
        while not self._stop.is_set():
            if self._enabled():
                try:
                    await self._poll_once()
                    await self._manage_holds()
                except Exception as exc:  # noqa: BLE001
                    logger.exception("sniper pass failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=poll)
            except asyncio.TimeoutError:
                continue

    async def _poll_once(self) -> None:
        target = self.settings.sniper_target_wallet
        async with AsyncClient(self.settings.solana_rpc_url) as client:
            sigs = await self._recent_signatures(client)
        if not sigs:
            return
        latest = sigs[0]
        if latest == self._last_sig:
            return
        # Walk from the newest backward until we hit the last seen signature.
        new_sigs: list[str] = []
        for sig in sigs:
            if sig == self._last_sig:
                break
            new_sigs.append(sig)
            if len(new_sigs) >= 30:
                break
        if not new_sigs:
            return
        for sig in reversed(new_sigs):
            try:
                await self._handle_signature(sig)
            except Exception as exc:  # noqa: BLE001
                logger.warning("sniper sig %s failed: %s", sig[:20], exc)
        self._last_sig = latest
        self.store.set("sniper_last_sig", latest)

    async def _recent_signatures(self, client: AsyncClient, limit: int = 20):
        resp = await client.get_signatures_for_address(
            Pubkey.from_string(self.settings.sniper_target_wallet),
            limit=limit,
            commitment="confirmed",
        )
        return [str(s.signature) for s in (resp.value or [])]

    async def _handle_signature(self, sig) -> None:
        from solders.signature import Signature

        if isinstance(sig, str):
            sig = Signature.from_string(sig)
        async with AsyncClient(self.settings.solana_rpc_url) as client:
            tx = await client.get_transaction(
                sig,
                commitment="confirmed",
                max_supported_transaction_version=0,
            )
        if tx.value is None:
            return
        # RPC returns (transaction, meta, slot, blockTime); the status+meta is
        # wrapped inside .transaction (EncodedTransactionWithStatusMeta).
        inner = tx.value.transaction
        if inner is None:
            return
        decoded = self._classify(getattr(inner, "meta", None))
        if not decoded:
            return
        mint = decoded["mint"]
        if mint in self._seen_mints:
            return
        self._seen_mints.add(mint)
        self.store.set("sniper_seen_mints", {m: 1 for m in sorted(self._seen_mints)})
        logger.info(
            "SNIPER new buy: mint=%s amount_raw=%s",
            mint,
            decoded.get("amount_raw"),
        )
        if self._mode() == "auto" and self.executor is not None:
            await self._auto_buy(mint, decoded)
        else:
            if self.notify:
                await self.notify(self, "sniper_new_buy", {"mint": mint, **decoded})

    def _classify(self, meta) -> dict | None:
        """Return {mint, amount_raw} if this tx is the target buying a NEW token,
        else None."""

        if getattr(meta, "pre_token_balances", None) is None:
            return None
        pre_map = _balance_map(meta.pre_token_balances)
        post_map = _balance_map(meta.post_token_balances)

        target = self.settings.sniper_target_wallet
        # New token bought: for the target wallet, a mint's balance went 0 -> >0
        # (or increased) where the mint is not SOL.
        bought: dict[str, int] = {}
        for mint, amt in post_map.get(target, {}).items():
            pre = pre_map.get(target, {}).get(mint, 0)
            delta = amt - pre
            if delta > 0 and mint != SOL_MINT:
                bought[mint] = delta
        if not bought:
            return None
        # Prefer the mint with the largest new balance (the "primary" buy).
        mint = max(bought, key=lambda m: bought[m])
        return {"mint": mint, "amount_raw": bought[mint]}

    async def _auto_buy(self, mint: str, decoded: dict) -> None:
        if self.executor is None:
            return
        amount_sol = float(self.config().get("buy_sol") or 0.2)
        if amount_sol <= 0:
            return
        try:
            res = await self.executor.sniper_buy(mint, amount_sol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SNIP auto-buy %s failed: %s", mint[:12], exc)
            if self.notify:
                await self.notify(self, "sniper_result", {
                    "ok": False, "mint": mint, "action": "buy",
                    "error": str(exc),
                })
            return
        self._held[mint] = {
            "mint": mint,
            "buy_ts": time.time(),
            "buy_price": decoded.get("price"),
            "ok": bool(res.get("ok")),
            "error": res.get("error"),
        }
        self.store.set(SNIPER_HOLD_KEY, self._held)
        if self.notify:
            await self.notify(self, "sniper_result", {
                "ok": bool(res.get("ok")), "mint": mint, "action": "buy",
                "error": res.get("error"),
            })

    async def _manage_holds(self) -> None:
        if self._mode() != "auto" or self.executor is None:
            return
        for mint, rec in list(self._held.items()):
            if rec.get("sold"):
                del self._held[mint]
                continue
            elapsed = time.time() - float(rec.get("buy_ts", 0))
            hold = max(0, int(self.config().get("hold_sec") or 7))
            if elapsed >= hold:
                await self._sell(mint, rec, "hold")
            else:
                cur = await self._current_price(mint)
                if cur is not None:
                    price_at = float(rec.get("buy_price") or 0)
                    if price_at > 0:
                        pct = (cur - price_at) / price_at * 100.0
                        cfg = self.config()
                        tp = float(cfg.get("tp_pct") or 0)
                        sl = float(cfg.get("sl_pct") or 0)
                        if tp and pct >= tp:
                            await self._sell(mint, rec, "tp")
                        elif sl and pct <= sl:
                            await self._sell(mint, rec, "sl")
        self.store.set(SNIPER_HOLD_KEY, self._held)

    async def _current_price(self, mint: str) -> float | None:
        try:
            from .gmgn import GmgnClient

            g = GmgnClient(self.settings.gmgn_api_base, self.settings.gmgn_api_key)
            info = await g.token_info(mint)
            price = ((info or {}).get("price") or {}).get("price")
            return float(price) if price else None
        except Exception as exc:  # noqa: BLE001
            logger.debug("sniper price read failed for %s: %s", mint, exc)
            return None

    async def _sell(self, mint: str, rec: dict, trigger: str) -> None:
        try:
            res = await self.executor.sniper_sell(mint)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SNIP sell %s (%s) failed: %s", mint[:12], trigger, exc)
            if self.notify:
                await self.notify(self, "sniper_result", {
                    "ok": False, "mint": mint, "action": "sell", "trigger": trigger,
                    "error": str(exc),
                })
            return
        rec["sold"] = True
        rec["sell_ts"] = time.time()
        rec["sell_trigger"] = trigger
        self.store.set(SNIPER_HOLD_KEY, self._held)
        if self.notify:
            await self.notify(self, "sniper_result", {
                "ok": bool(res.get("ok")), "mint": mint, "action": "sell",
                "trigger": trigger, "error": res.get("error"),
            })


def _balance_map(balances) -> dict[str, dict[str, int]]:
    """{owner: {mint: raw_amount}} from a list of token balance entries."""
    out: dict[str, dict[str, int]] = {}
    for b in balances or []:
        owner = getattr(b, "owner", None) or (b.get("owner") if isinstance(b, dict) else None)
        mint = getattr(b, "mint", None) or (b.get("mint") if isinstance(b, dict) else None)
        if not owner or not mint:
            continue
        amount = getattr(b, "ui_token_amount", None)
        raw = getattr(amount, "amount", "0") if amount else "0"
        try:
            raw = int(raw)
        except (TypeError, ValueError):
            raw = 0
        out.setdefault(owner, {})[mint] = raw
    return out
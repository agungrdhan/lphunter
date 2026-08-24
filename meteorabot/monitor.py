from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

from .api import MeteoraAPI
from .config import Settings
from .models import Position
from .pnl import record_close
from .store import Store

logger = logging.getLogger(__name__)

Notifier = Callable[["Monitor", str, dict], Awaitable[None]]

TP_KEY = "tp"
SL_KEY = "sl"
SL_EDGE_KEY = "sl_price"
REBALANCE_KEY = "rebalance"
REF_KEY = "ref_value"
USED_KEY = "used"
PENDING_KEY = "pending_reopens"
ARMED_AT_KEY = "armed_at"
OOR_SINCE_KEY = "oor_since"
REBAL_FIRED_AT_KEY = "rebal_fired_at"
USER_CLOSED_KEY = "user_closed"
PENDING_SL_KEY = "pending_sl_cnt"
PENDING_SL_AT_KEY = "pending_sl_at"
SL_CONFIRM_WINDOW = "sl_confirm_window"
SETTLE_SEC = 90  # wait for the data API PnL/PnL-to-settle before trusting TP/SL/Rebalance


def record_external_close(store, addr: str, pool: str = "") -> None:
    """Record a position that vanished on-chain without a recorded bot close.

    The user closed it manually in the DLMM app (or it was closed out-of-band).
    Recording this lets the reconciler treat it as 'closed externally' — not a
    'deploy missing / reopen dropped' — so a manual close stops generating
    self-diagnosis false positives.
    """
    try:
        store.record_execution({
            "ts": int(time.time()),
            "type": "close",
            "reason": "external",
            "position": addr,
            "pool": pool,
            "ok": True,
        })
    except Exception as exc:  # noqa: BLE001
        logger.warning("external-close ledger write failed for %s: %s", addr, exc)


class Monitor:
    def __init__(
        self,
        api: MeteoraAPI,
        store: Store,
        settings: Settings,
        notify: Notifier | None = None,
        zap_executor=None,
    ):
        self.api = api
        self.store = store
        self.settings = settings
        self.notify = notify
        self.zap_executor = zap_executor
        self._stop = asyncio.Event()
        self._last_positions: list[Position] = []
        self._rpc = None
        self._sl_verify_cache: dict[str, tuple[float, bool]] = {}

    def _rpc_client(self):
        if self._rpc is None:
            from solana.rpc.async_api import AsyncClient

            self._rpc = AsyncClient(self.settings.solana_rpc_url)
        return self._rpc

    def request_stop(self) -> None:
        self._stop.set()

    def set_zap_executor(self, executor) -> None:
        self.zap_executor = executor

    def _engine_on(self) -> bool:
        return bool(self.store and (self.store.get("engine_enabled", True)))

    def _label_ai_outcome(self, pos, reason: str) -> None:
        """Feed the AI learner the outcome of a closed position (win/loss)."""
        try:
            from .ai_learning import AILearningEngine

            ai = getattr(self, "ai", None)
            if ai is None or not ai.enabled():
                return
            # find the deploy record for this position (it carries features)
            deploy = None
            for rec in reversed(self.store.exec_log() or []):
                if (rec.get("position") or "") == pos.position_address and rec.get("type") == "deploy":
                    deploy = rec
                    break
            if deploy is None:
                return
            pnl = float(getattr(pos, "pnl_usd", 0.0) or 0.0)
            ai.record_outcome(deploy, reason or "", pnl)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ai outcome label failed: %s", exc)

    def _auto_cfg(self) -> dict:
        return self.store.get("automation") or {}

    def _resolve_strategy(self, st: dict, default: str = "spot") -> str:
        """Resolve the strategy to use for a rebalanced position.

        Priority: stored position strategy -> automation config strategy -> default.
        This prevents a rebalance from silently degrading a bid-ask position to
        spot when the stored state lost the strategy field.
        """
        if st.get("strategy"):
            return st["strategy"]
        auto = self._auto_cfg()
        if auto.get("strategy"):
            return auto["strategy"]
        return default

    def _rebalance_ready(self, st: dict) -> bool:
        """Whether a rebalance may fire again.

        Rebalance is intentionally repeatable: if the price moves above range
        again (e.g. a fresh jump), we want to re-centre the position. We suppress
        only a *repeat* within the cooldown window so a single out-of-range event
        can't loop; after the cooldown expires the trigger arms again.
        """
        fired_at = st.get(REBAL_FIRED_AT_KEY)
        if not fired_at:
            return True
        try:
            fired_at = float(fired_at)
        except (TypeError, ValueError):
            return True
        return (time.time() - fired_at) >= self.settings.rebalance_cooldown_min * 60

    def _copy_protections_to(self, old_pos, old_st: dict, new_addrs: list[str], used_extra: dict | None = None) -> None:
        """Carry over the full setup to a rebalanced position (armed fresh).

        Copies strategy, bin range, capital (last_amount_sol), TP/SL/Price-SL and
        Rebalance so the reopened position is a faithful clone of the one that
        was closed. `used_extra` carries the consumed trigger flags (e.g.
        {"rebal": True}) so the fresh position does NOT immediately re-trigger.
        """
        new_st = {
            "strategy": self._resolve_strategy(old_st),
            "bins": int(old_st.get("bins") or self._auto_cfg().get("bins", 70) or 70),
        }
        if old_st.get("last_amount_sol"):
            new_st["last_amount_sol"] = float(old_st["last_amount_sol"])
        for key in (TP_KEY, SL_KEY, SL_EDGE_KEY):
            if old_st.get(key) is not None:
                new_st[key] = old_st.get(key)
        if old_st.get(REBALANCE_KEY):
            new_st[REBALANCE_KEY] = True
        new_st[USED_KEY] = dict(used_extra or {})
        new_st[ARMED_AT_KEY] = time.time()
        # Start the rebalance cooldown on the freshly-opened position so it can't
        # re-trigger in a loop, but WILL re-arm once the cooldown expires.
        new_st[REBAL_FIRED_AT_KEY] = time.time()
        for addr in new_addrs:
            self.store.set_position_state(addr, new_st)

    def _auto_arm_unprotected(self, positions: list[Position], states: dict) -> None:
        """Protect any live position missing TP/SL/rebalance using the automation profile."""
        cfg = self.store.get("automation") or {}
        if not cfg.get("enabled") or cfg.get("paused"):
            return
        tp = cfg.get("tp")
        sl = cfg.get("sl")
        rebal = bool(cfg.get("rebalance"))
        if tp is None and sl is None and not rebal:
            return
        for pos in positions:
            st = states.get(pos.position_address) or {}
            if st.get(USER_CLOSED_KEY):
                # User closed this manually — do not re-arm it.
                continue
            has_protection = (
                st.get(TP_KEY) is not None
                or st.get(SL_KEY) is not None
                or st.get(SL_EDGE_KEY) is not None
                or st.get(REBALANCE_KEY)
            )
            if has_protection:
                continue
            new_st = {
                "strategy": st.get("strategy", cfg.get("strategy", "spot")),
                "bins": int(st.get("bins") or cfg.get("bins", 50) or 50),
                **st,
            }
            if tp is not None:
                new_st[TP_KEY] = float(tp)
            if sl is not None:
                new_st[SL_KEY] = float(sl)
            if rebal:
                new_st[REBALANCE_KEY] = True
            new_st[USED_KEY] = st.get(USED_KEY) or {}
            new_st[ARMED_AT_KEY] = time.time()
            self.store.set_position_state(pos.position_address, new_st)
            logger.warning(
                "auto-armed unprotected position %s with TP %s / SL %s / rebalance %s",
                pos.position_address, tp, sl, rebal,
            )

    async def scan_once(self) -> tuple[list[Position], list, dict | None]:
        await self._drain_pending_reopens()
        positions, pools, total = await self.api.all_open_positions(
            self.settings.wallet_address
        )
        if self.notify:
            await self.notify(self, "scan", {"positions": positions})
        states = self.store.positions_state()

        # Keep armed state in sync: refresh `seen` for live positions, stamp
        # `missing_since` for addresses that vanished, and prune only after the
        # address has been continuously absent for a grace period. Freshly
        # armed-but-not-yet-indexed positions are never dropped immediately.
        now = int(time.time())
        live_addrs = {p.position_address for p in positions}
        pending = self.store.get(PENDING_KEY) or {}
        mutated = False
        for addr, st in states.items():
            if addr in live_addrs or addr in pending:
                refreshed = False
                if int(st.get("seen") or 0) < now - 300:
                    st = {**st, "seen": now}
                    refreshed = True
                if "missing_since" in st:
                    st = {k: v for k, v in st.items() if k != "missing_since"}
                    refreshed = True
                if refreshed:
                    states[addr] = st
                    mutated = True
            elif "missing_since" not in st:
                states[addr] = {**st, "missing_since": now}
                mutated = True
        grace = max(60, self.settings.close_detect_grace_sec)  # prune (and record external close) after N sec absence
        stale = [
            a for a, st in states.items()
            if a not in live_addrs
            and a not in pending
            and now - int(st.get("missing_since") or 0) > grace
        ]
        if stale:
            for a in stale:
                # The position was tracked but vanished on-chain with no recorded
                # bot close -> the user closed it manually. Tell the reconciler
                # it was an external close (not deploy missing / reopen dropped).
                record_external_close(self.store, a, (states.get(a) or {}).get("pool", ""))
                states.pop(a, None)
            mutated = True
        if mutated:
            self.store.set("positions", states)

        # Auto-arm safety net: any live position that somehow has no protection
        # state (e.g. an earlier open failed to persist config) gets armed with
        # the automation profile's TP/SL/rebalance so it is never left exposed.
        self._auto_arm_unprotected(positions, states)

        def armed(pos) -> bool:
            st = states.get(pos.position_address) or {}
            return bool(
                st.get(SL_EDGE_KEY) is not None
                or st.get(REBALANCE_KEY)
            )

        armed_positions = [p for p in positions if armed(p)]
        if armed_positions:
            try:
                client = self._rpc_client()
                for p in armed_positions:
                    live = await self._live_pool_price(client, p)
                    if live is not None:
                        p.pool_active_price = live
            except Exception as exc:  # noqa: BLE001
                logger.warning("live price refresh failed: %s", exc)
        for pos in positions:
            await self._check_pos(pos)
        self._last_positions = list(positions)
        return positions, pools, total

    def _armed(self, pos: Position) -> bool:
        st = self._active_state(pos)
        return bool(
            st.get(SL_EDGE_KEY) is not None or st.get(REBALANCE_KEY)
        )

    def _active_state(self, pos: Position) -> dict:
        return self.store.positions_state().get(pos.position_address) or {}

    def _queue_reopen(self, pos: Position, st: dict, re_res: dict) -> None:
        pend = dict(self.store.get(PENDING_KEY) or {})
        amount = float(re_res.get("amount_sol") or 0)
        if amount <= 0:
            # fall back to the position's last value so we never queue a $0 reopen
            amount = float(st.get("last_amount_sol") or getattr(pos, "liquidity_usd", 0.0) or 0)
        pend[pos.position_address] = {
            "pool": pos.pool_address,
            "amount_sol": amount,
            "strategy": st.get("strategy", "spot"),
            "bins": int(st.get("bins", 50) or 50),
            "protections": {k: st.get(k) for k in (TP_KEY, SL_KEY, SL_EDGE_KEY) if st.get(k) is not None},
            "rebalance": bool(st.get(REBALANCE_KEY)),
            "ts": int(time.time()),
        }
        # remember the deployed size for later reuse/timeouts
        st2 = {**st, "last_amount_sol": amount}
        self.store.set_position_state(pos.position_address, st2)
        self.store.set(PENDING_KEY, pend)
        logger.info("queued auto-reopen for %s (%.4f SOL)", pos.position_address, amount)

    async def _drain_pending_reopens(self) -> None:
        pend = self.store.get(PENDING_KEY) or {}
        if not pend:
            return
        now = int(time.time())
        changed = False
        live_pools = {p.pool_address for p in (self._last_positions or [])}
        for addr, rec in list(pend.items()):
            if now - int(rec.get("ts", 0)) > 900:  # give up after 15 min
                del pend[addr]
                changed = True
                continue
            if not float(rec.get("amount_sol") or 0):
                changed = True
                continue
            if rec.get("pool") in live_pools:
                del pend[addr]  # already opened (e.g. by autofarm); nothing to do
                changed = True
                continue
            try:
                res = await self.zap_executor.open_position(
                    pool_address=rec["pool"],
                    amount_sol=rec["amount_sol"],
                    strategy=rec.get("strategy", "spot"),
                    bins=int(rec.get("bins", 50)),
                )
                if res.get("ok"):
                    base = {
                        "strategy": rec.get("strategy", "spot"),
                        "bins": int(rec.get("bins", 50)),
                        **{k: v for k, v in (rec.get("protections") or {}).items() if v is not None},
                    }
                    if rec.get("amount_sol"):
                        base["last_amount_sol"] = float(rec["amount_sol"])
                    if rec.get("rebalance"):
                        base[REBALANCE_KEY] = True
                    # Consume the rebalance flag on the re-opened position so it
                    # can't immediately re-trigger (avoids close/reopen loops).
                    used_extra = {"rebal": True} if rec.get("rebalance") else {}
                    self._copy_protections_to(
                        None, base, res.get("positions"), used_extra=used_extra
                    )
                    del pend[addr]
                    changed = True
                    logger.info("queued auto-reopen succeeded for %s", addr)
                    try:
                        self.store.record_execution({
                            "ts": int(time.time()),
                            "type": "deploy",
                            "reason": "reopen_drain",
                            "position": (res.get("positions") or [res.get("position")] or [None])[0],
                            "pool": rec.get("pool"),
                            "ok": True,
                            "amount_sol": rec.get("amount_sol"),
                            "strategy": rec.get("strategy", "spot"),
                            "bins": int(rec.get("bins", 50)),
                        })
                    except Exception:  # noqa: BLE001
                        logger.exception("reopen drain ledger write failed")
            except Exception as exc:  # noqa: BLE001
                logger.warning("pending reopen retry for %s failed: %s", addr, exc)
        if changed:
            self.store.set(PENDING_KEY, pend)

    async def _fast_price_pass(self) -> None:
        """Real-time on-chain price check (~every few sec) for armed positions.

        Runs on a fast cadence so PnL-based TP/SL get confirmed quickly: we fetch
        the fresh API positions once per pass and evaluate each armed position
        through `_check_pos`, whose SL confirmation counter then sees consecutive
        readings ~3s apart (instead of every 5-minute scan). Rebalance is handled
        directly off the live on-chain price to dodge the stale-PnL guard.
        """
        last = getattr(self, "_last_positions", []) or []
        # Skip positions that are closed or user-closed — they linger in
        # _last_positions after a rebalance/manual close and must not re-fire
        # (prevents the close->reopen->re-trigger loop seen on HdVKGFUjok).
        armed = []
        for p in last:
            if getattr(p, "is_closed", False):
                continue
            st = self._active_state(p)
            if st.get(USER_CLOSED_KEY):
                continue
            if self._armed(p):
                armed.append(p)
        if not armed:
            return

        fired = False
        # Throttle the API-backed PnL confirmation so we don't hammer the data
        # API every fast tick; only run it every N passes (~15s). The pure
        # price-based rebalance trigger stays on every tick.
        tick = getattr(self, "_fast_tick", 0) + 1
        self._fast_tick = tick
        do_pnl_check = (tick % 5 == 0) or any(
            self._active_state(p).get(SL_KEY) is not None
            or self._active_state(p).get(TP_KEY) is not None
            or self._active_state(p).get(SL_EDGE_KEY) is not None
            for p in armed
        )
        try:
            client = self._rpc_client()
            fresh_positions = None
            for p in armed:
                live = await self._live_pool_price(client, p)
                st = self._active_state(p)
                used = st.get(USED_KEY) or {}
                # Price-based rebalance: validated with the live on-chain price,
                # run directly (the fast path also needs to avoid the stale-PnL
                # guard for a freshly-opened position).
                if st.get(REBALANCE_KEY) and self._rebalance_ready(st):
                    if live is not None and p.max_price > 0 and live > p.max_price * (
                        1 + self.settings.rebalance_up_pct / 100.0
                    ):
                        if fresh_positions is None:
                            fresh_positions, _, _ = await self.api.all_open_positions(
                                self.settings.wallet_address
                            )
                        fresh = next(
                            (q for q in fresh_positions if q.position_address == p.position_address),
                            None,
                        )
                        if fresh is not None:
                            f = await self._live_pool_price(client, fresh)
                            if f is not None:
                                fresh.pool_active_price = f
                            await self._check_pos(fresh, skip_guards=True)
                        fired = True
                        break
                # PnL-based TP/SL (+ price-SL): evaluate on a throttled cadence so
                # the SL confirmation counter sees consecutive readings within the
                # confirmation window without hammering the API every tick.
                if do_pnl_check and (
                    st.get(SL_KEY) is not None or st.get(TP_KEY) is not None
                    or st.get(SL_EDGE_KEY) is not None
                ):
                    if fresh_positions is None:
                        fresh_positions, _, _ = await self.api.all_open_positions(
                            self.settings.wallet_address
                        )
                    fresh = next(
                        (q for q in fresh_positions if q.position_address == p.position_address),
                        None,
                    )
                    if fresh is not None and live is not None:
                        fresh.pool_active_price = live
                        await self._check_pos(fresh)
                    fired = True
                    break
        except Exception as exc:  # noqa: BLE001
            logger.warning("fast price pass failed: %s", exc)
        if fired:
            self._last_positions = []

    @staticmethod
    async def _live_pool_price(client, pos: Position) -> float | None:
        """Real-time pool price via on-chain active bin (uncached), anchored to the API price."""
        try:
            from solders.pubkey import Pubkey

            info = await client.get_account_info(Pubkey.from_string(pos.pool_address), "confirmed")
            if info.value is None:
                return None
            d = bytes(info.value.data)
            if len(d) < 82:
                return None
            active = int.from_bytes(d[76:80], "little", signed=True)
            bs = int.from_bytes(d[80:82], "little")
            base_price = getattr(pos, "pool_active_price", None)
            api_active = getattr(pos, "pool_active_bin_id", None)
            if (
                base_price and base_price > 0
                and api_active is not None and bs > 0
            ):
                base = 1 + bs / 10000.0
                return float(base_price) * (base ** (active - api_active))
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("live price read failed for %s: %s", pos.pool_address, exc)
            return None

    async def _is_dead_coin(self, pool_address: str) -> bool:
        """True if recent (15m) volatility is below the stale-coin cutoff."""
        import httpx

        try:
            now = int(time.time())
            async with httpx.AsyncClient(
                base_url=self.settings.data_api_base, timeout=20
            ) as h:
                d = (
                    await h.get(
                        f"/pools/{pool_address}/ohlcv",
                        params={
                            "timeframe": "5m",
                            "start_time": now - 15 * 60,
                            "end_time": now,
                        },
                    )
                ).json()
            candles = (d or {}).get("data") or []
            if len(candles) < 2:
                # Not enough data -> can't confirm life; treat as NOT dead (be safe)
                return False
            hi = max(float(c.get("high") or 0) for c in candles)
            lo = min(float(c.get("low") or 0) for c in candles)
            if lo <= 0:
                return False
            vol = (hi - lo) / lo * 100.0
            return vol < self.settings.oor_exit_vol_max
        except Exception as exc:  # noqa: BLE001
            logger.warning("dead-coin vol check failed for %s: %s", pool_address, exc)
            return False

    async def _check_pos(self, pos: Position, skip_guards: bool = False) -> None:
        states = self.store.positions_state()
        st = states.get(pos.position_address) or {}
        tp = st.get(TP_KEY)
        sl = st.get(SL_KEY)
        sl_edge = st.get(SL_EDGE_KEY)
        rebal = bool(st.get(REBALANCE_KEY))
        used = st.get(USED_KEY) or {}

        tp = float(tp) if tp is not None else None
        sl = float(sl) if sl is not None else None
        sl_edge = float(sl_edge) if sl_edge is not None else None
        if st.get(USER_CLOSED_KEY):
            # The user intentionally closed this position (manual zap-out). Do NOT
            # re-trigger rebalance/TP/SL or auto-arm it — leave the closed capital
            # alone instead of firing a rebalance on an already-closed position.
            return
        if tp is None and sl is None and sl_edge is None and not rebal:
            return

        # Settle guard: freshly-armed / freshly-deployed positions report garbage
        # PnL (e.g. -100%) from the data API before the indexer settles. Do not
        # fire TP/SL/Rebalance until the position has warmed up, and ignore
        # impossible PnL (full loss) as an un-settled reading.
        armed_at = float(st.get(ARMED_AT_KEY) or 0)
        if not skip_guards and armed_at and (time.time() - armed_at) < SETTLE_SEC:
            logger.debug(
                "position %s still settling (%.0fs ago); skipping trigger evaluation",
                pos.position_address, time.time() - armed_at,
            )
            return
        pnl_pct = pos.pnl_pct
        if not skip_guards and pnl_pct <= -99.0:
            logger.warning(
                "position %s reports pnl %.0f%% (impossible/unsettled); treating as not-settled, skipping",
                pos.position_address, pnl_pct,
            )
            return
        if not skip_guards and pnl_pct >= 99.0:
            logger.warning(
                "position %s reports pnl %.0f%% (impossible/unsettled); treating as not-settled, skipping",
                pos.position_address, pnl_pct,
            )
            return
        triggered = False
        reason = None
        used_key = None

        # Stale/dead out-of-range exit: a position sitting out of range for a long
        # time in a low-volatility coin earns no fees and its rebalance/TP trigger
        # may never fire. Free the capital by closing to SOL.
        oor_now: bool | None = None
        if not triggered and self.settings.oor_exit_enabled:
            oor_now = pos.is_out_of_range
            if pos.pool_active_price is not None and pos.max_price > 0 and pos.min_price > 0:
                # authoritative in-range check when the API flag is unreliable
                oor_now = not (pos.min_price <= pos.pool_active_price <= pos.max_price)
        oor_since = float(st.get(OOR_SINCE_KEY) or 0)
        if not used.get("oor"):
            if oor_now:
                if not oor_since:
                    self.store.set_position_state(
                        pos.position_address, {**st, OOR_SINCE_KEY: time.time()}
                    )
                elif (time.time() - oor_since) >= self.settings.oor_exit_min_sec:
                    dead = await self._is_dead_coin(pos.pool_address)
                    if dead:
                        reason, used_key, triggered = "OOR_STALE", "oor", True
                        logger.info(
                            "OOR_STALE: %s out of range %.0fs, low vol -> closing",
                            pos.position_address, time.time() - oor_since,
                        )
            else:
                # back in range -> reset timer
                if oor_since:
                    st = {**st, OOR_SINCE_KEY: 0}
                    self.store.set_position_state(pos.position_address, st)

        if tp is not None and not used.get(TP_KEY):
            if pnl_pct >= tp:
                reason, used_key, triggered = "TP", TP_KEY, True
        if not triggered and sl is not None and not used.get(SL_KEY):
            if pnl_pct <= -sl:
                # Wick/volatility guard: confirm the SL reading across several
                # consecutive scans within a short window before acting. A single
                # momentary -16% PnL wick (then a fast rebound) must not zap a
                # healthy position — the Dinger false-SL regression.
                confirm = max(1, int(self.settings.sl_confirm_scans or 1))
                win = max(0, int(self.settings.sl_confirm_window_sec or 0))
                now = time.time()
                cnt = int(st.get(PENDING_SL_KEY) or 0)
                first_at = float(st.get(PENDING_SL_AT_KEY) or now)
                if win > 0 and now - first_at > win:
                    cnt, first_at = 0, now  # stale window -> reset
                if cnt + 1 >= confirm:
                    # Confirmations passed — but before actually closing, verify
                    # on-chain that the loss is real (guards against a persistent
                    # but wrong data-API mark). Only on the live-execution path
                    # (dry-run just reports the trigger, no funds move).
                    if (not self.settings.auto_zap_dry_run
                            and self.zap_executor is not None and not skip_guards):
                        real = await self._confirm_sl_onchain(pos)
                    else:
                        real = True
                    if real:
                        reason, used_key, triggered = "SL", SL_KEY, True
                        logger.info(
                            "SL confirmed on-chain for %s (est real loss)",
                            pos.position_address,
                        )
                    else:
                        logger.warning(
                            "SL on-chain check DISPUTED api loss for %s (pnl %.2f%%); skipping close",
                            pos.position_address, pnl_pct,
                        )
                        # Reset the pending counter so we don't re-verify (and
                        # re-run the batched RPC) on every subsequent tick.
                        self.store.set_position_state(
                            pos.position_address,
                            {**st, PENDING_SL_KEY: 0, PENDING_SL_AT_KEY: 0},
                        )
                else:
                    self.store.set_position_state(
                        pos.position_address,
                        {
                            **st,
                            PENDING_SL_KEY: cnt + 1,
                            PENDING_SL_AT_KEY: first_at,
                        },
                    )
            else:
                # PnL recovered above the SL threshold -> reset any pending count.
                if st.get(PENDING_SL_KEY):
                    self.store.set_position_state(
                        pos.position_address,
                        {**st, PENDING_SL_KEY: 0, PENDING_SL_AT_KEY: 0},
                    )
        if not triggered and sl_edge is not None and not used.get("slp"):
            if (
                pos.min_price > 0
                and pos.pool_active_price is not None
                and pos.pool_active_price < pos.min_price * (1 - sl_edge / 100.0)
            ):
                reason, used_key, triggered = "SL_PRICE", "slp", True
        if not triggered and rebal and self._rebalance_ready(st) and pos.max_price > 0:
            if (
                pos.pool_active_price is not None
                and pos.pool_active_price > pos.max_price * (1 + self.settings.rebalance_up_pct / 100.0)
            ):
                reason, used_key, triggered = "REBALANCE", "rebal", True

        if triggered:
            logger.info(
                "%s trigger for %s (pnl %s%%)", reason, pos.position_address, pnl_pct,
            )
            ok, error = True, None
            facts: dict = {}
            executed = False
            if not self.settings.auto_zap_dry_run and self.zap_executor is not None:
                try:
                    if reason == "REBALANCE":
                        re_res = await self._run_rebalance(pos, st, used, used_key)
                        if re_res.get("ok") and re_res.get("positions"):
                            # Mark the same trigger consumed on the new position so it
                            # cannot immediately re-trigger (prevents rebalance loops).
                            self._copy_protections_to(
                                pos, st, re_res.get("positions"), used_extra={used_key: True}
                            )
                            record_close(self.store, pos)
                            self._label_ai_outcome(pos, reason)
                        elif re_res.get("closed"):
                            if re_res.get("skip_reopen"):
                                # Intentional: dead/low-vol coin — keep SOL, do not requeue.
                                ok, error = (
                                    True,
                                    "position closed to SOL; not reopening (dead/low-vol coin)",
                                )
                            else:
                                ok, error = (
                                    False,
                                    "position closed to SOL; reopen queued — will retry automatically",
                                )
                                self._queue_reopen(pos, st, re_res)
                            record_close(self.store, pos)
                            self._label_ai_outcome(pos, reason)
                        elif re_res.get("skipped"):
                            # Config safety net: reopen is disabled so nothing was
                            # closed and the position keeps its capital. Start the
                            # cooldown so we don't re-fire the same rebalance every
                            # scan, but DO allow it to re-arm after the cooldown.
                            ok, error = False, re_res.get("error") or "rebalance skipped"
                            used = {**used, used_key: True}
                            st = {
                                **st,
                                USED_KEY: used,
                                REBAL_FIRED_AT_KEY: time.time(),
                            }
                            self.store.set_position_state(pos.position_address, st)
                        elif re_res.get("ok") is False:
                            ok, error = False, re_res.get("error") or "rebalance failed"
                    else:
                        plan = await self.zap_executor.zap_out(pos)
                        ok, error = plan.ok, plan.error
                        facts = getattr(plan, "facts", {}) or {}
                        if plan.ok:
                            record_close(self.store, pos)
                            self._label_ai_outcome(pos, reason)
                    executed = True
                except Exception as exc:
                    logger.exception("%s execution failed", reason)
                    ok, error = False, str(exc)
                if ok:
                    used = {**used, used_key: True}
                    st = {**st, USED_KEY: used}
                    self.store.set_position_state(pos.position_address, st)
                if executed and self.store is not None:
                    try:
                        import time as _t

                        self.store.record_execution({
                            "ts": int(_t.time()),
                            "type": "zap" if reason != "REBALANCE" else "rebalance",
                            "reason": reason,
                            "position": pos.position_address,
                            "pool": pos.pool_address,
                            "ok": ok,
                            "error": error,
                            "result_positions": (re_res or {}).get("positions") if reason == "REBALANCE" else (facts or {}).get("token_swapped"),
                            "reopened": bool(re_res.get("positions")) if reason == "REBALANCE" else None,
                            "queued_reopen": bool(re_res.get("closed")) if reason == "REBALANCE" else None,
                        })
                    except Exception:
                        logger.exception("execution ledger write failed")
            else:
                used = {**used, used_key: True}
                st = {**st, USED_KEY: used}
                self.store.set_position_state(pos.position_address, st)
            if self.notify:
                await self.notify(
                    self,
                    "zap",
                    {
                        "position": pos,
                        "reason": reason,
                        "dry_run": self.settings.auto_zap_dry_run,
                    },
                )
                if executed:
                    await self.notify(
                        self,
                        "zap_result",
                        {
                            "position": pos,
                            "ok": ok,
                            "error": error,
                            "facts": facts,
                            "reason": reason,
                            "reopened_positions": (re_res or {}).get("positions") if reason == "REBALANCE" else None,
                            "reopened": bool(re_res.get("positions")) if reason == "REBALANCE" else False,
                            "skipped_rebalance": bool((re_res or {}).get("skipped")) if reason == "REBALANCE" else False,
                        },
                    )

    async def _confirm_sl_onchain(self, pos: Position) -> bool:
        """Return True only if on-chain state confirms a REAL loss for this position.

        Used to double-check a data-API pnlPctChange that is about to fire an SL.
        If we can't determine on-chain value (or it disputes the loss) we return
        False so the bot refuses to close a healthy position on a glitchy mark.
        """
        cached = self._sl_verify_cache.get(pos.position_address)
        if cached and time.time() - cached[0] < 20:
            return cached[1]
        try:
            from solders.pubkey import Pubkey
            from .dlmm_ix import decode_position_v2

            client = self._rpc_client()
            resp = await client.get_multiple_accounts(
                [
                    Pubkey.from_string(pos.pool_address),
                    Pubkey.from_string(pos.position_address),
                ],
                commitment="confirmed",
            )
            vals = (resp.value or []) if resp.value else []
            if len(vals) < 2 or vals[0] is None or vals[1] is None:
                logger.warning(
                    "SL on-chain verify unavailable for %s (account unreadable)",
                    pos.position_address,
                )
                return True  # can't confirm the loss is FALSE -> allow the SL
            pool_bytes = bytes(vals[0].data)
            pos_bytes = bytes(vals[1].data)
            if len(pool_bytes) < 82 or len(pos_bytes) < 8000:
                return True
            active_id = int.from_bytes(pool_bytes[76:80], "little", signed=True)
            bin_step = int.from_bytes(pool_bytes[80:82], "little")
            dec = decode_position_v2(pos_bytes)
            if dec is None or bin_step <= 0:
                return True
            lower, upper, shares = dec
            filled = [i for i, s in enumerate(shares) if s > 0]
            if not filled:
                return True
            base = 1 + bin_step / 10000.0
            mid = lower + filled[len(filled) // 2]
            rel_bins = float(active_id - mid)
            if rel_bins > 0:
                est_pct = (1.0 - base ** rel_bins) * 100.0
            else:
                est_pct = (base ** abs(rel_bins) - 1.0) * 100.0
            tol = max(5.0, float(self.settings.sl_confirm_scans or 3))
            result = est_pct <= -tol
            self._sl_verify_cache[pos.position_address] = (time.time(), result)
            return result
        except Exception as exc:  # noqa: BLE001
            logger.warning("SL on-chain verify failed for %s: %s", pos.position_address, exc)
            return True  # can't verify -> proceed with the API-driven SL

    async def _run_rebalance(self, pos, st: dict, used: dict, used_key: str) -> dict:
        """Execute a rebalance that was already validated (price above range).

        Extracted so both the scan path and the fast price pass can run it. The
        fast pass calls this DIRECTLY (with a live on-chain price) rather than
        re-routing through _check_pos, whose data-API PnL / settle guards would
        skip a freshly-opened position that still reports 100% PnL.
        """
        try:
            re_res = await asyncio.wait_for(
                self.zap_executor.rebalance(
                    pos,
                    strategy=self._resolve_strategy(st),
                    bins=int(st.get("bins")
                             or self._auto_cfg().get("bins", 70) or 70),
                    amount_sol=float(st.get("last_amount_sol") or 0)
                    or None,
                ),
                timeout=180,
            )
        except asyncio.TimeoutError:
            logger.error(
                "rebalance for %s timed out; queuing reopen to retry", pos.position_address
            )
            re_res = {
                "ok": False,
                "error": "rebalance timed out",
                "closed": True,
                "amount_sol": st.get("last_amount_sol")
                or getattr(pos, "liquidity_usd", 0.0),
            }
        return re_res

    async def run_forever(self) -> None:
        interval = max(5, self.settings.scan_interval_sec)
        fast = max(1, self.settings.fast_price_interval_sec)
        while not self._stop.is_set():
            if not self._engine_on():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    continue
            try:
                await self.scan_once()
            except Exception as exc:
                logger.exception("scan failed: %s", exc)
                if self.notify:
                    try:
                        await self.notify(self, "error", {"error": str(exc)})
                    except Exception:
                        logger.exception("failed to notify error")
            # fast real-time price passes between full scans
            deadline = asyncio.get_running_loop().time() + interval
            while asyncio.get_running_loop().time() < deadline:
                await self._fast_price_pass()
                await asyncio.sleep(fast)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=0)
            except asyncio.TimeoutError:
                continue


async def build_monitor(
    settings: Settings, notify: Notifier | None = None
) -> Monitor:
    from .api import build_client

    api = build_client(settings.data_api_base)
    store = Store(settings.state_file)
    return Monitor(api, store, settings, notify)
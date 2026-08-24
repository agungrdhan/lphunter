"""Self-diagnosis engine: reconciles every execution intent against the actual
state reported by Meteora / the chain, and surfaces structured "findings" so a
misalignment (a message that lied, a setup not executed, a wrong execution) can
be traced back to the code that caused it.

This is diagnostic + safe-heal only: it never opens/closes positions. It records
findings for later review and optionally re-arms unprotected positions (already
handled in monitor.scan_once).
"""

from __future__ import annotations

import asyncio
import logging
import time

from .api import MeteoraAPI
from .config import Settings
from .store import Store

logger = logging.getLogger(__name__)

TP_KEY = "tp"
SL_KEY = "sl"
REBALANCE_KEY = "rebalance"

PENDING_KEY = "pending_reopens"
FINDINGS_LIMIT = 60


class Reconciler:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        api: MeteoraAPI,
        notify=None,
    ):
        self.settings = settings
        self.store = store
        self.api = api
        self.notify = notify
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        self._stop.set()

    async def aclose(self) -> None:
        pass

    async def run_forever(self) -> None:
        interval = max(60, self.settings.reconcile_interval_sec)
        while not self._stop.is_set():
            if self._store_engine_on():
                try:
                    await self.reconcile()
                except Exception as exc:
                    logger.exception("reconcile failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def _store_engine_on(self) -> bool:
        return bool(self.store and (self.store.get("engine_enabled", True)))

    async def reconcile(self) -> list[dict]:
        """Fetch ground truth and diff against ledger + state. Returns findings."""
        import time as _t

        findings: list[dict] = []
        user = self.settings.wallet_address
        logger.info("reconcile pass start (wallet %s)…", (user or "")[:10])

        # --- Ground truth: open positions per pool from Meteora ---
        open_positions = []
        open_pools: dict[str, list[str]] = {}
        try:
            pools, _ = await self.api.open_portfolio(user)
            for pool in pools:
                open_pools.setdefault(pool.pool_address, [])
                try:
                    poss = await self.api.open_positions_for_pool(pool.pool_address, user)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("recon pool %s failed: %s", pool.pool_address, exc)
                    continue
                for p in poss:
                    open_positions.append(p)
                    if p.position_address not in open_pools[pool.pool_address]:
                        open_pools[pool.pool_address].append(p.position_address)
        except Exception as exc:  # noqa: BLE001
            logger.warning("reconcile could not fetch ground truth: %s", exc)
            return findings

        open_addrs = {p.position_address for p in open_positions}
        states = self.store.positions_state()

        # positions we recorded as having been closed (zap/TP/SL/rebalance or the
        # watcher's external-close when the user closed manually in Meteora) —
        # a deploy whose position we also closed later is expected to be gone
        closed_addrs = {
            r.get("position")
            for r in self._recent_ledger(3600 * 24)
            if (r.get("type") in ("zap", "rebalance", "close")) and r.get("position")
        }

        # --- Check 1: every recent ledger "deploy" should have produced an open, funded position ---
        # Only inspect deploys from the last 30 min. Older deploy records are no
        # longer actionable (the position either materialized, was closed, or is a
        # stale/legacy ghost) — flagging them repeatedly just creates noise.
        for rec in self._recent_ledger(30 * 60):
            typ = rec.get("type")
            if typ == "deploy":
                pos = rec.get("position")
                pool = rec.get("pool")
                if pos and pos not in open_addrs:
                    # If we later recorded a close for this same position, then it
                    # WAS opened and is just closed now -> not a deploy failure.
                    if pos in closed_addrs:
                        continue
                    findings.append(self._finding(
                        code="DEPLOY_MISSING",
                        severity="high",
                        detail=f"deploy of {pos[:10]} in pool {pool[:10]} recorded as OK but no open on-chain position found (and no close recorded)",
                        rec=rec,
                    ))
                elif pos and pos in open_addrs:
                    st = states.get(pos) or {}
                    if not (st.get(TP_KEY) or st.get(SL_KEY) or st.get(REBALANCE_KEY)):
                        findings.append(self._finding(
                            code="DEPLOY_UNARMED",
                            severity="medium",
                            detail=f"deploy {pos[:10]} open on-chain but TP/SL/rebalance not armed in state",
                            rec=rec,
                        ))
        # --- Check 2: rebalance "closed" should have requeued; queued must drain ---
        pending = self.store.get(PENDING_KEY) or {}
        pending_pools = {
            r.get("pool") for r in (pending or {}).values()
        }
        # Pools that have a successful reopen/deploy record AFTER a close were NOT
        # dropped — the reopen eventually landed, so don't flag them.
        reopen_records = [
            r for r in self._recent_ledger(3600 * 3)
            if r.get("type") == "deploy" and r.get("ok") and r.get("pool")
        ]
        reopened_pools: dict[str, float] = {}
        for r in reopen_records:
            ts = int(r.get("ts") or 0)
            if r["pool"] not in reopened_pools or ts > reopened_pools[r["pool"]]:
                reopened_pools[r["pool"]] = ts
        for rec in self._recent_ledger(3600 * 3):
            if rec.get("type") == "rebalance":
                if rec.get("queued_reopen") and rec.get("pool"):
                    pool = rec["pool"]
                    still_open_in_pool = pool in open_pools
                    later_reopen = reopened_pools.get(pool, 0) > int(rec.get("ts") or 0)
                    if (not still_open_in_pool and pool not in pending_pools
                            and not later_reopen):
                        findings.append(self._finding(
                            code="REOPEN_DROPPED",
                            severity="high",
                            detail=f"rebalance closed {rec['position'][:10]} but pool {pool[:10]} has no open position and no pending reopen",
                            rec=rec,
                        ))
        # --- Check 3: duplicate positions in one pool (should never happen) ---
        for pool, addrs in open_pools.items():
            if len(addrs) > 1:
                findings.append(self._finding(
                    code="DUPLICATE_POSITION",
                    severity="high",
                    detail=f"pool {pool[:10]} has {len(addrs)} open positions (should be 1): {[a[:10] for a in addrs]}",
                    rec=None,
                ))

        if findings:
            # Dedup: avoid re-flagging the same underlying issue every cycle AND
            # within the same batch (multiple ledger records can produce several
            # identical findings for one position in a single pass — the root
            # cause of the repeated REOPEN_DROPPED notifications).
            seen: set[tuple] = set()
            new_findings: list[dict] = []
            for f in findings:
                rec = f.get("rec") or {}
                key = (
                    f.get("code"),
                    (rec.get("position") or "")[:10],
                    (rec.get("pool") or "")[:10],
                )
                if key in seen:
                    continue
                if self._already_reported(f):
                    continue
                seen.add(key)
                new_findings.append(f)
            for f in new_findings:
                self.store.add_finding(f)
            if new_findings and self.notify:
                try:
                    await self.notify(self, "recon", {"findings": new_findings})
                except Exception as exc:
                    logger.warning("recon notify failed: %s", exc)
            logger.info("reconcile found %d misalignment(s): %s",
                        len(new_findings), [f["code"] for f in new_findings])
        return findings

    def _already_reported(self, finding: dict) -> bool:
        from datetime import datetime, timedelta, timezone

        rec = finding.get("rec") or {}
        pos = (rec.get("position") or "")[:10]
        code = finding.get("code")
        now = datetime.now(timezone.utc)
        for f in self.store.findings():
            if f.get("code") != code:
                continue
            fpos = ((f.get("rec") or {}).get("position") or "")[:10]
            if pos and fpos != pos:
                continue
            ts = float(f.get("ts") or 0)
            if now.timestamp() - ts < 1800:  # 30 min cooldown
                return True
        return False

    def _recent_ledger(self, window_sec: int) -> list[dict]:
        now = int(time.time())
        return [r for r in self.store.exec_log() if now - int(r.get("ts") or 0) <= window_sec]

    def _finding(self, code: str, severity: str, detail: str, rec: dict | None) -> dict:
        return {
            "ts": int(time.time()),
            "code": code,
            "severity": severity,
            "detail": detail,
            "rec": rec or {},
            "engine": "reconciler",
        }

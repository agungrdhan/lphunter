"""PNL tracking: record realized PNL on closes and report Today's/Monthly progress.

Realized PNL is recorded per position close, bucketed by Jakarta (WIB, GMT+7) date.
A scheduler pushes a daily report at 01:00 WIB. Menus read the same store, so they
show Today's PNL + Month-to-date PNL (realized + current unrealized from the API).
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .api import MeteoraAPI
from .config import Settings
from .store import Store

logger = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Jakarta")  # WIB, GMT+7
PNL_KEY = "pnl"


def _wib_day(ts: int | None = None) -> str:
    dt = datetime.fromtimestamp(ts, TZ) if ts else datetime.now(TZ)
    return dt.strftime("%Y-%m-%d")


IMPLAUSIBLE_PCT = 90.0  # treat |pnl_pct| above this as an un-settled/false reading


def record_close(store: Store, position, *, pnl: float | None = None, flag: str | None = None) -> None:
    """Record a realized PNL for a closed position (bucketed by WIB day).

    `pnl` overrides the API-derived value when the caller has a more accurate
    (on-chain reconciled) realized amount. `flag` tags the event (e.g. "false_sl")
    so it can be excluded from reports.
    """
    sym = getattr(position, "token_x", "") or ""
    if pnl is not None:
        value = float(pnl)
    else:
        pnl_usd = float(getattr(position, "pnl_usd", 0.0) or 0.0)
        pct = float(getattr(position, "pnl_pct", 0.0) or 0.0)
        if pnl_usd != 0:
            value = pnl_usd
        else:
            # Fallback approximation. A position reporting a ~full loss (e.g. -100%)
            # right after deploy is an un-settled/false reading (e.g. a false SL on a
            # healthy position). Do NOT book a fake full-deposit loss from that.
            if abs(pct) >= IMPLAUSIBLE_PCT:
                value = 0.0
                flag = flag or "unsettled"
                logger.warning(
                    "pnl pct %.0f%% implausible (unsettled/false) for %s; booking %0.0f",
                    pct, sym, value,
                )
            else:
                dep = float(getattr(position, "total_deposit", 0.0) or 0.0)
                value = dep * pct / 100.0
    ts = int(time.time())
    key = _wib_day(ts)
    state = store.get(PNL_KEY) or {}
    days = dict(state.get("days") or {})
    d = dict(days.get(key) or {"realized": 0.0, "trades": 0, "events": []})
    d["realized"] = d.get("realized", 0.0) + (value or 0.0)
    d["trades"] = d.get("trades", 0) + 1
    ev = []
    for e in (d.get("events") or [])[-199:]:
        ev.append(e)
    ev.append((ts, round(value or 0.0, 4), sym, flag))
    d["events"] = ev
    days[key] = d
    days = {k: v for k, v in sorted(days.items()) if k >= (datetime.now(TZ) - timedelta(days=120)).strftime("%Y-%m-%d")}
    state["days"] = days
    store.set(PNL_KEY, state)


def revise_false_sl_events(store: Store, *, window_hours: int = 24) -> int:
    """Remove previously-booked false-SL (unsettled) events from the report.

    Fixes PNL report inflation: the flaky `-100%` PnL reading used to book a fake
    full-deposit loss on healthy positions. Events tagged 'unsettled'/'false_sl'
    are dropped and the day totals recomputed. Returns remove count.
    """
    now = int(time.time())
    cutoff = now - window_hours * 3600
    state = store.get(PNL_KEY) or {}
    days = dict(state.get("days") or {})
    removed = 0
    for key, d in list(days.items()):
        events = list(d.get("events") or [])
        kept = []
        for e in events:
            lst = list(e) if isinstance(e, (list, tuple)) else []
            flag = lst[3] if len(lst) > 3 else None
            if flag in ("unsettled", "false_sl"):
                removed += 1
                continue
            kept.append(e)
        if len(kept) != len(events):
            realized = sum(
                (float(e[1]) if (isinstance(e, (list, tuple)) and len(e) > 1) else 0.0)
                for e in kept
            )
            days[key] = {
                **d,
                "realized": round(realized, 4),
                "trades": len(kept),
                "events": kept,
            }
    state["days"] = days
    store.set(PNL_KEY, state)
    return removed


def repair_known_false_events(store: Store) -> int:
    """One-time migration: drop historical full-deposit-loss events that were
    booked from un-settled/false `-100%` PnL readings (e.g. false SLs on healthy
    positions). Only targets clear-cut near-total losses in the recent window
    that could not have been real for a 0.1 SOL position. Returns count removed."""
    now = int(time.time())
    cutoff = now - 72 * 3600  # last 3 days
    state = store.get(PNL_KEY) or {}
    days = dict(state.get("days") or {})
    removed = 0
    for key, d in list(days.items()):
        events = list(d.get("events") or [])
        kept = []
        for e in events:
            lst = list(e) if isinstance(e, (list, tuple)) else []
            ts, val = (lst + [None])[:2]
            flag = lst[3] if len(lst) > 3 else None
            if flag in ("unsettled", "false_sl"):
                removed += 1
                continue
            if (
                flag is None
                and ts is not None and int(ts) >= cutoff
                and val is not None
                and abs(float(val)) >= 6.0  # near-total loss of ~0.1 SOL deposit
            ):
                removed += 1
                continue
            kept.append(e)
        if len(kept) != len(events):
            realized = sum(
                (float(e[1]) if (isinstance(e, (list, tuple)) and len(e) > 1) else 0.0)
                for e in kept
            )
            days[key] = {
                **d,
                "realized": round(realized, 4),
                "trades": len(kept),
                "events": kept,
            }
    state["days"] = days
    store.set(PNL_KEY, state)
    return removed


def today_realized(store: Store) -> float:
    state = store.get(PNL_KEY) or {}
    return float((state.get("days") or {}).get(_wib_day(), {}).get("realized", 0.0))


def month_realized(store: Store) -> float:
    m = datetime.now(TZ).strftime("%Y-%m")
    state = store.get(PNL_KEY) or {}
    return sum(
        float(v.get("realized", 0.0))
        for k, v in (state.get("days") or {}).items()
        if k.startswith(m)
    )


def month_breakdown(store: Store) -> list[tuple[str, float, int]]:
    m = datetime.now(TZ).strftime("%Y-%m")
    state = store.get(PNL_KEY) or {}
    out = []
    for k, v in sorted((state.get("days") or {}).items()):
        if k.startswith(m):
            out.append((k, float(v.get("realized", 0.0)), int(v.get("trades", 0))))
    return out


def recent_daily_brief(store: Store, n: int = 8) -> str:
    """Compact day-by-day PNL line: [11 Aug: 🟢 +1.12] [12 Aug: 🔴 -0.80]"""
    state = store.get(PNL_KEY) or {}
    days = state.get("days") or {}
    ordered = [k for k in sorted(days.keys(), reverse=True) if days[k].get("trades", 0) > 0]
    ordered = list(reversed(ordered[:n]))
    parts = []
    for k in ordered:
        r = float(days[k].get("realized", 0.0))
        dt = datetime.strptime(k, "%Y-%m-%d")
        em = "🟢" if r >= 0 else "🔴"
        parts.append(f"[{int(dt.strftime('%d'))} {dt.strftime('%b')}: {em} {r:+.2f}]")
    return " ".join(parts) if parts else "—"


class PnlTracker:
    def __init__(self, settings: Settings, store: Store, api: MeteoraAPI, notify=None):
        self.settings = settings
        self.store = store
        self.api = api
        self.notify = notify
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        self._stop.set()

    async def aclose(self) -> None:
        pass

    async def _unrealized_usd(self) -> float | None:
        try:
            _, _, total = await self.api.all_open_positions(self.settings.wallet_address)
            return float((total or {}).get("pnl") or 0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("pnl unrealized fetch failed: %s", exc)
            return None

    async def _daily_report(self) -> None:
        if not self.notify:
            return
        yday = (datetime.now(TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
        state = (self.store.get(PNL_KEY) or {}).get("days") or {}
        d = state.get(yday, {})
        realized = float(d.get("realized", 0.0))
        trades = int(d.get("trades", 0))
        month = datetime.now(TZ).strftime("%Y-%m")
        month_r = sum(
            float(v.get("realized", 0.0)) for k, v in state.items() if k.startswith(month)
        )
        sign = "+" if realized >= 0 else "-"
        lines = [
            f"📊 <b>Daily PNL Report</b> — {yday}",
            f"Realized: <b>{sign}${abs(realized):,.2f}</b> · {trades} closed",
        ]
        if trades:
            lines.append(
                f"Best: {max((e[1] for e in (d.get('events') or [])), default=0):+,.2f} · "
                f"Worst: {min((e[1] for e in (d.get('events') or [])), default=0):+,.2f}"
            )
        lines.append(f"Month-to-date ({month}): <b>{'+' if month_r >= 0 else ''}${month_r:,.2f}</b>")
        unreal = await self._unrealized_usd()
        if unreal is not None:
            lines.append(f"Open positions (unrealized): <b>{'+' if unreal >= 0 else ''}${unreal:,.2f}</b>")
        brief = recent_daily_brief(self.store)
        if brief != "—":
            lines.append("")
            lines.append("Day-by-day:")
            lines.append(brief)
        await self.notify(self, "pnl", {"text": "\n".join(lines)})

    async def run_forever(self) -> None:
        reported: set[str] = set()
        while not self._stop.is_set():
            try:
                now = datetime.now(TZ)
                day = now.strftime("%Y-%m-%d")
                if now.hour == 1 and now.minute < 2 and day not in reported:
                    reported.add(day)
                    await self._daily_report()
                if now.hour == 2 and now.minute < 2:
                    reported = {k for k in reported if k.startswith(now.strftime("%Y-%m"))}
            except Exception as exc:  # noqa: BLE001
                logger.exception("pnl scheduler error: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=60)
            except asyncio.TimeoutError:
                continue
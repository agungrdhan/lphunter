from __future__ import annotations

import math
from typing import Optional

from .models import Position

FILL = "█"
EMPTY = "░"
BAR_LEFT = "["
BAR_RIGHT = "]"
CURSOR = "▼"
DIVIDER = "─" * 28


def range_progress(current: Optional[float], lo: float, hi: float):
    if current is None or hi <= lo:
        return 0.0, "nan"
    if current < lo:
        return 0.0, "below"
    if current > hi:
        return 100.0, "above"
    pct = (current - lo) / (hi - lo) * 100.0
    return pct, "in"


def percent_below_lower(price: Optional[float], lo: float) -> Optional[float]:
    if price is None or lo <= 0:
        return None
    if price >= lo:
        return 0.0
    return (lo - price) / lo * 100.0


def percent_above_upper(price: Optional[float], hi: float) -> Optional[float]:
    if price is None or hi <= 0:
        return None
    if price <= hi:
        return 0.0
    return (price - hi) / hi * 100.0


def ascii_progress_bar(position: Position, width: int = 16) -> str:
    pct, side = range_progress(position.pool_active_price, position.min_price, position.max_price)

    if side == "below":
        return f"{CURSOR}{BAR_LEFT}{FILL * width}{BAR_RIGHT}"
    if side == "above":
        return f"{BAR_LEFT}{FILL * width}{BAR_RIGHT}{CURSOR}"

    # In range: always solid-left, needle at price %, dots-right. Clamp the needle
    # to keep at least one dot on each extreme so the pattern stays consistent.
    marker_index = max(0, min(width - 1, int(round(pct / 100.0 * (width - 1)))))
    if marker_index >= width:
        marker_index = width - 1
    # guarantee at least one trailing dot even at the very top
    if marker_index == width - 1:
        marker_index = width - 2
    bar = FILL * marker_index + CURSOR + EMPTY * (width - marker_index - 1)
    return f"{BAR_LEFT}{bar}{BAR_RIGHT}"


def fmt_usd(value: float, sign: bool = False) -> str:
    v = abs(value)
    if v >= 1000:
        body = f"{v:,.0f}"
    elif v >= 1:
        body = f"{v:,.2f}"
    else:
        body = f"{v:,.4f}"
    prefix = "-" if value < 0 else ("+" if sign and value > 0 else "")
    return f"{prefix}${body}"


def fmt_mcap(value: float) -> str:
    """Compact market-cap display: $X.XXK / $X.XXM / $X.XXB (USD)."""
    v = abs(value)
    prefix = "-" if value < 0 else ""
    if v >= 1e9:
        return f"{prefix}${v / 1e9:,.2f}B"
    if v >= 1e6:
        return f"{prefix}${v / 1e6:,.2f}M"
    if v >= 1e3:
        return f"{prefix}${v / 1e3:,.2f}K"
    return f"{prefix}${v:,.2f}"


def fmt_pct(value: float, sign: bool = True) -> str:
    sign_str = "+" if sign and value > 0 else ""
    return f"{sign_str}{value:.2f}%"


def fmt_price(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    if value == 0:
        return "0"
    magnitude = abs(value)
    if magnitude >= 1000:
        return f"{value:,.2f}"
    if magnitude >= 1:
        return f"{value:.4f}"
    return f"{value:.6g}"


def fmt_amount(amount: float, decimals: int = 6) -> str:
    magnitude = abs(amount)
    if magnitude >= 1000:
        return f"{amount:,.2f}"
    if magnitude >= 1:
        return f"{amount:.4f}"
    return f"{amount:.{decimals}g}"


def progress_bar(pct: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100.0 * width))
    bar = FILL * filled + EMPTY * (width - filled)
    return f"{BAR_LEFT}{bar}{BAR_RIGHT} {pct:3.0f}%"


def token_name(value: str) -> str:
    if not value:
        return "?"
    if len(value) <= 12:
        return value
    return f"{value[:4]}…{value[-4:]}"


def html_esc(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def html_bold(text: str) -> str:
    return f"<b>{html_esc(text)}</b>"


def position_status_tag(pos: Position) -> str:
    status = pos.is_out_of_range
    if pos.pool_active_price is None:
        return "unknown"
    if pos.pool_active_price < pos.min_price:
        return "below"
    if pos.pool_active_price > pos.max_price:
        return "above"
    return "in range"


def format_position(
    pos: Position,
    index: Optional[int] = None,
    state: Optional[dict] = None,
    mcap_factor: Optional[float] = None,
) -> str:
    lines: list[str] = []
    tx, ty = token_name(pos.token_x), token_name(pos.token_y)
    header = f"📊 {tx}/{ty}"
    if index is not None:
        header = f"📊 #{index} {tx}/{ty}"
    lines.append(html_bold(header))
    lines.append(f"Pool: {token_name(pos.pool_address)}")

    # Strategy label (Spot / Curve / Bid-Ask) from the armed position state.
    st = state or {}
    strategy = (st.get("strategy") or "").lower()
    if strategy in ("spot", "curve", "bidask"):
        label = {"spot": "Spot", "curve": "Curve", "bidask": "Bid-Ask"}[strategy]
    else:
        label = (st.get("strategy") or "").title() or "—"
    lines.append(f"🧭 Strategy: <b>{label}</b>")

    cur = pos.pool_active_price
    lo, hi = pos.min_price, pos.max_price
    if mcap_factor:
        lo_m = lo * mcap_factor
        hi_m = hi * mcap_factor
    else:
        lo_m = hi_m = None
    lines.append("Range:")
    if lo_m is not None and hi_m is not None:
        lines.append(f"  {fmt_mcap(lo_m)} ─── {fmt_mcap(hi_m)} (mcap)")
    else:
        lines.append(f"  {fmt_price(lo)} ─── {fmt_price(hi)}")
    lines.append(f"  {ascii_progress_bar(pos)}")

    if cur is None:
        lines.append("  current price: n/a")
    elif cur < lo:
        below = percent_below_lower(cur, lo)
        if mcap_factor:
            lines.append(f"  current: {fmt_mcap(cur * mcap_factor)}  (-{below:.1f}% below range)")
        else:
            lines.append(f"  current: {fmt_price(cur)}  (-{below:.1f}% below range)")
    elif cur > hi:
        above = percent_above_upper(cur, hi)
        if mcap_factor:
            lines.append(f"  current: {fmt_mcap(cur * mcap_factor)}  (+{above:.1f}% above range)")
        else:
            lines.append(f"  current: {fmt_price(cur)}  (+{above:.1f}% above range)")
    else:
        if mcap_factor:
            lines.append(f"  current: {fmt_mcap(cur * mcap_factor)}  (in range)")
        else:
            lines.append(f"  current: {fmt_price(cur)}  (in range)")

    lines.append(f"🥢 My liquidity: {fmt_usd(pos.liquidity_usd)}")
    if pos.unrealized.balance_token_x.usd_float or pos.unrealized.balance_token_x.amount_float:
        lines.append(
            f"   X {tx}: {fmt_amount(pos.unrealized.balance_token_x.amount_float)} ({fmt_usd(pos.unrealized.balance_token_x.usd_float)})"
        )
    if pos.unrealized.balance_token_y.usd_float or pos.unrealized.balance_token_y.amount_float:
        lines.append(
            f"   Y {ty}: {fmt_amount(pos.unrealized.balance_token_y.amount_float)} ({fmt_usd(pos.unrealized.balance_token_y.usd_float)})"
        )

    pnl_emoji = ""
    if pos.pnl_pct > 0:
        pnl_emoji = "🟢"
    elif pos.pnl_pct < 0:
        pnl_emoji = "🔴"
    lines.append(f"💵 PNL: {pnl_emoji} {fmt_usd(pos.pnl_usd, sign=True)} ({fmt_pct(pos.pnl_pct)})")
    lines.append(f"   Deposit: {fmt_usd(pos.total_deposit)}")

    fees = pos.claimable_fees_usd
    lines.append(f"💰 Claimable fees: {fmt_usd(fees)}")
    if pos.unrealized.unclaimed_fee_token_x.usd_float or pos.unrealized.unclaimed_fee_token_x.amount_float:
        lines.append(
            f"   X {tx}: {fmt_amount(pos.unrealized.unclaimed_fee_token_x.amount_float)} ({fmt_usd(pos.unrealized.unclaimed_fee_token_x.usd_float)})"
        )
    if pos.unrealized.unclaimed_fee_token_y.usd_float or pos.unrealized.unclaimed_fee_token_y.amount_float:
        lines.append(
            f"   Y {ty}: {fmt_amount(pos.unrealized.unclaimed_fee_token_y.amount_float)} ({fmt_usd(pos.unrealized.unclaimed_fee_token_y.usd_float)})"
        )

    if pos.pool_active_bin_id is not None and pos.lower_bin_id and pos.upper_bin_id:
        lines.append(
            f"Bins: {pos.lower_bin_id} … {pos.upper_bin_id}  (active {pos.pool_active_bin_id})"
        )
    return "\n".join(lines)


def format_portfolio_summary(total: dict | None, count: int) -> str:
    if not total or not count:
        return "No open DLMM positions for this wallet."
    lines = [
        f"📦 {count} open position(s)",
        f"Current balance: {fmt_usd(float(total.get('balances', 0) or 0))}",
        f"Unclaimed fees: {fmt_usd(float(total.get('unclaimedFees', 0) or 0))}",
        f"PNL: {fmt_usd(float(total.get('pnl', 0) or 0), sign=True)} ({fmt_pct(float(total.get('pnlPctChange', 0) or 0))})",
    ]
    return "\n".join(lines)
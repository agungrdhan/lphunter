from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


def _f(value, default=0.0) -> float:
    if value is None or value == "" or value == "null":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass
class TokenAmount:
    amount: str = "0"
    usd: str = "0"

    @property
    def amount_float(self) -> float:
        return _f(self.amount)

    @property
    def usd_float(self) -> float:
        return _f(self.usd)


@dataclass
class UnrealizedPnl:
    balances: float = 0.0
    balance_token_x: TokenAmount = field(default_factory=TokenAmount)
    balance_token_y: TokenAmount = field(default_factory=TokenAmount)
    unclaimed_fee_token_x: TokenAmount = field(default_factory=TokenAmount)
    unclaimed_fee_token_y: TokenAmount = field(default_factory=TokenAmount)

    @classmethod
    def from_dict(cls, data: dict | None) -> "UnrealizedPnl":
        if not data:
            return cls()
        return cls(
            balances=_f(data.get("balances")),
            balance_token_x=TokenAmount(
                amount=data.get("balanceTokenX", {}).get("amount", "0"),
                usd=data.get("balanceTokenX", {}).get("usd", "0"),
            ),
            balance_token_y=TokenAmount(
                amount=data.get("balanceTokenY", {}).get("amount", "0"),
                usd=data.get("balanceTokenY", {}).get("usd", "0"),
            ),
            unclaimed_fee_token_x=TokenAmount(
                amount=data.get("unclaimedFeeTokenX", {}).get("amount", "0"),
                usd=data.get("unclaimedFeeTokenX", {}).get("usd", "0"),
            ),
            unclaimed_fee_token_y=TokenAmount(
                amount=data.get("unclaimedFeeTokenY", {}).get("amount", "0"),
                usd=data.get("unclaimedFeeTokenY", {}).get("usd", "0"),
            ),
        )


@dataclass
class Position:
    position_address: str
    pool_address: str
    token_x: str = ""
    token_y: str = ""
    token_x_mint: str = ""
    token_y_mint: str = ""
    min_price: float = 0.0
    max_price: float = 0.0
    lower_bin_id: int = 0
    upper_bin_id: int = 0
    pool_active_bin_id: Optional[int] = None
    pool_active_price: Optional[float] = None
    is_closed: bool = False
    is_out_of_range: Optional[bool] = None
    pnl_usd: float = 0.0
    pnl_pct: float = 0.0
    total_deposit: float = 0.0
    unrealized: UnrealizedPnl = field(default_factory=UnrealizedPnl)

    @classmethod
    def from_pnl_response(
        cls,
        data: dict,
        pool_address: str,
        token_x: str = "",
        token_y: str = "",
        token_x_mint: str = "",
        token_y_mint: str = "",
    ) -> "Position":
        return cls(
            position_address=data.get("positionAddress", ""),
            pool_address=pool_address,
            token_x=token_x or "",
            token_y=token_y or "",
            token_x_mint=token_x_mint or "",
            token_y_mint=token_y_mint or "",
            min_price=_f(data.get("minPrice")),
            max_price=_f(data.get("maxPrice")),
            lower_bin_id=int(data.get("lowerBinId", 0) or 0),
            upper_bin_id=int(data.get("upperBinId", 0) or 0),
            pool_active_bin_id=data.get("poolActiveBinId"),
            pool_active_price=(
                float(data["poolActivePrice"]) if data.get("poolActivePrice") else None
            ),
            is_closed=bool(data.get("isClosed", False)),
            is_out_of_range=data.get("isOutOfRange"),
            pnl_usd=_f(data.get("pnlUsd")),
            pnl_pct=_f(data.get("pnlPctChange")),
            total_deposit=_f(data.get("unrealizedPnl", {}).get("balances")),
            unrealized=UnrealizedPnl.from_dict(data.get("unrealizedPnl")),
        )

    @property
    def liquidity_usd(self) -> float:
        return self.unrealized.balances

    @property
    def claimable_fees_usd(self) -> float:
        return self.unrealized.unclaimed_fee_token_x.usd_float + self.unrealized.unclaimed_fee_token_y.usd_float


@dataclass
class PoolSummary:
    pool_address: str
    token_x: str = ""
    token_y: str = ""
    token_x_mint: str = ""
    token_y_mint: str = ""
    balances: float = 0.0
    unclaimed_fees: float = 0.0
    pnl: float = 0.0
    pnl_pct: float = 0.0
    total_deposit: float = 0.0
    positions: list[str] = field(default_factory=list)

    @classmethod
    def from_portfolio_item(cls, data: dict) -> "PoolSummary":
        return cls(
            pool_address=data.get("poolAddress", ""),
            token_x=data.get("tokenX", ""),
            token_y=data.get("tokenY", ""),
            token_x_mint=data.get("tokenXMint", ""),
            token_y_mint=data.get("tokenYMint", ""),
            balances=_f(data.get("balances")),
            unclaimed_fees=_f(data.get("unclaimedFees")),
            pnl=_f(data.get("pnl")),
            pnl_pct=_f(data.get("pnlPctChange")),
            total_deposit=_f(data.get("totalDeposit")),
            positions=list(data.get("listPositions", [])),
        )
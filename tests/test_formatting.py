from meteorabot.formatting import (
    ascii_progress_bar,
    fmt_pct,
    fmt_usd,
    percent_below_lower,
    range_progress,
)
from meteorabot.models import Position


def _pos(min_price=100.0, max_price=200.0, active=150.0):
    return Position(
        position_address="p",
        pool_address="pool",
        token_x="SOL",
        token_y="USDC",
        min_price=min_price,
        max_price=max_price,
        pool_active_price=active,
    )


def test_range_progress_in_range():
    pct, side = range_progress(150.0, 100.0, 200.0)
    assert side == "in"
    assert abs(pct - 50.0) < 1e-6


def test_range_progress_below():
    pct, side = range_progress(50.0, 100.0, 200.0)
    assert side == "below"
    assert pct == 0.0


def test_range_progress_above():
    pct, side = range_progress(300.0, 100.0, 200.0)
    assert side == "above"
    assert pct == 100.0


def test_percent_below_lower():
    assert percent_below_lower(90.0, 100.0) == 10.0
    assert percent_below_lower(100.0, 100.0) == 0.0
    assert percent_below_lower(150.0, 100.0) == 0.0
    assert percent_below_lower(None, 100.0) is None


def test_ascii_bar_in_range():
    bar = ascii_progress_bar(_pos(active=150.0), width=10)
    assert bar.startswith("[")
    assert "▼" in bar


def test_ascii_bar_below_left():
    bar = ascii_progress_bar(_pos(active=50.0), width=10)
    assert bar.startswith("▼[")


def test_ascii_bar_above_right():
    bar = ascii_progress_bar(_pos(active=300.0), width=10)
    assert bar.endswith("]▼")


def test_fmt_usd():
    assert fmt_usd(1234.6) == "$1,235"
    assert fmt_usd(12.34) == "$12.34"
    assert fmt_usd(-0.123, sign=True) == "-$0.1230"


def test_fmt_pct():
    assert fmt_pct(7.4) == "+7.40%"
def test_percent_above_upper():
    from meteorabot.formatting import percent_above_upper
    assert percent_above_upper(0.000175406, 0.000166872) is not None
    assert round(percent_above_upper(0.000175406, 0.000166872), 2) == 5.11
    assert percent_above_upper(0.0001, 0.00016) == 0.0
    assert percent_above_upper(None, 0.1) is None

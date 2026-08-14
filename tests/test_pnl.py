from __future__ import annotations

from pathlib import Path

from meteorabot.pnl import (
    PNL_KEY,
    record_close,
    repair_known_false_events,
    revise_false_sl_events,
)
from meteorabot.store import Store


class FakePos:
    pnl_usd = 0.0
    pnl_pct = 0.0
    total_deposit = 7.6
    token_x = "TEST"
    is_closed = False


def make_store(tmp_path) -> Store:
    return Store(Path(tmp_path) / "state.json")


def test_record_close_skips_implausible_pct(tmp_path):
    st = make_store(tmp_path)
    p = FakePos()
    p.pnl_pct = -100.0  # un-settled false SL reading
    record_close(st, p)
    days = (st.get(PNL_KEY) or {}).get("days") or {}
    for d in days.values():
        assert d["realized"] == 0.0, "false -100% must not book a fake loss"
        for e in d["events"]:
            assert e[1] == 0.0


def test_record_close_books_normal_pct(tmp_path):
    st = make_store(tmp_path)
    p = FakePos()
    p.pnl_pct = 10.0
    p.total_deposit = 7.6
    record_close(st, p)
    days = (st.get(PNL_KEY) or {}).get("days") or {}
    assert any(d["realized"] > 0.5 for d in days.values())


def test_repair_removes_known_false_events(tmp_path):
    st = make_store(tmp_path)
    # simulate historical untagged full-loss events
    st.set(PNL_KEY, {"days": {
        "2026-08-12": {
            "realized": -7.6, "trades": 1,
            "events": [[9999999000, -7.6, "Plumber"]],
        }
    }})
    n = repair_known_false_events(st)
    assert n == 1
    d = (st.get(PNL_KEY) or {}).get("days", {}).get("2026-08-12", {})
    assert d["realized"] == 0.0 and d["trades"] == 0


def test_revise_removes_tagged_events(tmp_path):
    st = make_store(tmp_path)
    st.set(PNL_KEY, {"days": {
        "2026-08-12": {
            "realized": -7.0, "trades": 1,
            "events": [[9999999000, -7.0, "Plumber", "unsettled"]],
        }
    }})
    n = revise_false_sl_events(st)
    assert n == 1

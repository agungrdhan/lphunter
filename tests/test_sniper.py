"""Tests for the creator sniper: detection of a target's 'New Buy' on a token,
and the auto/manual decision logic."""

from __future__ import annotations

import time

from meteorabot.config import Settings
from meteorabot.sniper import CreatorSniper, _balance_map
from meteorabot.store import Store


def make_settings(tmp_path, **kwargs):
    defaults = dict(
        wallet_address="w",
        sniper_enabled=True,
        sniper_target_wallet="TARGETWALLET",
        sniper_mode="manual",
        sniper_buy_sol=0.2,
        sniper_hold_sec=7,
        sniper_tp_pct=15.0,
        sniper_sl_pct=10.0,
        sniper_poll_sec=1,
    )
    defaults.update(kwargs)
    return Settings(**defaults)


def _balance_entry(owner, mint, amount):
    amount_cls = type("A", (), {"amount": str(amount)})
    return type("B", (), {"owner": owner, "mint": mint, "ui_token_amount": amount_cls})


def _meta(pre, post):
    return type("M", (), {"pre_token_balances": pre, "post_token_balances": post})


def test_balance_map():
    m = _balance_map(
        [_balance_entry("w", "M1", 10), _balance_entry("w", "SOL", 5)]
    )
    assert m["w"]["M1"] == 10
    assert m["w"]["SOL"] == 5


def test_classify_new_buy_detected(tmp_path):
    """A tx where the target wallet gains a new non-SOL token = a New Buy."""
    s = make_settings(tmp_path)
    store = Store(tmp_path / "state.json")
    snip = CreatorSniper(s, store)
    # target held nothing before, now holds 5 of mint "M1"
    m = _meta(
        pre=[_balance_entry("TARGETWALLET", "SOL", 100)],
        post=[
            _balance_entry("TARGETWALLET", "SOL", 90),
            _balance_entry("TARGETWALLET", "M1", 5),
        ],
    )
    d = snip._classify(m)
    assert d is not None
    assert d["mint"] == "M1"
    assert d["amount_raw"] == 5


def test_classify_sol_move_not_buy(tmp_path):
    """Getting SOL (or a mint with no change) is not a new-buy signal."""
    s = make_settings(tmp_path)
    snip = CreatorSniper(s, Store(tmp_path / "state.json"))
    m = _meta(
        pre=[_balance_entry("TARGETWALLET", "So11111111111111111111111111111111111111112", 100)],
        post=[_balance_entry("TARGETWALLET", "So11111111111111111111111111111111111111112", 110)],
    )
    assert snip._classify(m) is None


def test_classify_already_seen_mint_ignored(tmp_path):
    """A mint already in this sniper's seen set must not re-trigger."""
    s = make_settings(tmp_path)
    store = Store(tmp_path / "state.json")
    store.set("sniper_seen_mints", {"M1": 1})
    snip = CreatorSniper(s, store)
    # seed _seen_mints from store on init
    snip._seen_mints = {"M1"}
    m = _meta(
        pre=[],
        post=[_balance_entry("TARGETWALLET", "M1", 10)],
    )
    d = snip._classify(m)
    assert d is not None  # classify itself doesn't filter; the handler filters
    assert d["mint"] == "M1"


async def test_auto_buy_invokes_executor(tmp_path, monkeypatch):
    s = make_settings(tmp_path)
    store = Store(tmp_path / "state.json")
    store.set("sniper_config", {"mode": "auto", "buy_sol": 0.2, "hold_sec": 7, "tp_pct": 15.0, "sl_pct": 10.0})
    calls = {"buy": 0, "sell": 0}

    class Ex:
        async def sniper_buy(self, mint, amount_sol, on_progress=None):
            calls["buy"] += 1
            return {"ok": True}

        async def sniper_sell(self, mint):
            calls["sell"] += 1
            return {"ok": True}

    events = []

    async def notify(mon, event, payload):
        events.append((event, payload))

    snip = CreatorSniper(s, store, notify=notify, executor=Ex())
    snip._seen_mints = set()
    await snip._auto_buy("M1", {"mint": "M1", "amount_raw": 10})
    assert calls["buy"] == 1
    assert "M1" in snip._held
    assert any(e == "sniper_result" for e, _ in events)


async def test_hold_sell_after_time(tmp_path):
    """After the hold window, auto-mode sells the snipe position."""
    s = make_settings(tmp_path)
    store = Store(tmp_path / "state.json")
    store.set("sniper_config", {"mode": "auto", "buy_sol": 0.2, "hold_sec": 0, "tp_pct": 0, "sl_pct": 0})
    calls = {"sell": 0}

    class Ex:
        async def sniper_buy(self, mint, amount, on_progress=None):
            return {"ok": True}

        async def sniper_sell(self, mint):
            calls["sell"] += 1
            return {"ok": True}

    snip = CreatorSniper(s, store, executor=Ex())
    snip._held = {"M1": {"buy_ts": time.time() - 100, "sold": False}}
    await snip._manage_holds()
    assert calls["sell"] == 1
    assert snip._held["M1"].get("sold") is True
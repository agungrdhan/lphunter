from __future__ import annotations

from meteorabot.config import Settings
from meteorabot.monitor import (
    Monitor,
    TP_KEY,
    SL_KEY,
    SL_EDGE_KEY,
    REBALANCE_KEY,
    USED_KEY,
    ARMED_AT_KEY,
    OOR_SINCE_KEY,
    REBAL_FIRED_AT_KEY,
    USER_CLOSED_KEY,
)
from meteorabot.store import Store


class FakeAPI:
    def __init__(self, positions):
        self._positions = positions

    async def all_open_positions(self, user):
        return list(self._positions), [], None


class _FakeResp:
    def __init__(self, data):
        self._data = data
    def json(self):
        return self._data


def make_position(addr="p1", value=200.0, active_px=0.0002, pnl_pct=0.0):
    from meteorabot.models import Position, UnrealizedPnl

    return Position(
        position_address=addr,
        pool_address="pool",
        token_x="TOAD",
        token_y="SOL",
        min_price=0.0001,
        max_price=0.0003,
        pool_active_price=active_px,
        total_deposit=value,
        pnl_pct=pnl_pct,
        unrealized=UnrealizedPnl(balances=value),
    )


def make_settings(tmp_path, **kwargs):
    defaults = dict(
        wallet_address="wallet",
        auto_zap_dry_run=True,
        scan_interval_sec=1,
    )
    defaults.update(kwargs)
    return Settings(**defaults)


async def test_no_trigger_within_levels(tmp_path):
    store = Store(tmp_path / "state.json")
    events = []
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5})

    async def notify(monitor, event, payload):
        events.append(event)

    api = FakeAPI([make_position(pnl_pct=2.0)])
    monitor = Monitor(api, store, make_settings(tmp_path), notify)
    await monitor.scan_once()
    assert events == ["scan"]


async def test_tp_trigger_on_pnl(tmp_path):
    store = Store(tmp_path / "state.json")
    events = []
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5})

    async def notify(monitor, event, payload):
        events.append((event, payload))

    api = FakeAPI([make_position(pnl_pct=11.0)])
    monitor = Monitor(api, store, make_settings(tmp_path), notify)
    await monitor.scan_once()
    hits = [p for e, p in events if e == "zap"]
    assert hits and hits[0]["reason"] == "TP"
    assert store.positions_state()["p1"][USED_KEY][TP_KEY] is True


async def test_sl_trigger_on_pnl(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    api = FakeAPI([make_position(pnl_pct=-6.0)])
    monitor = Monitor(api, store, make_settings(tmp_path, sl_confirm_scans=1), notify)
    await monitor.scan_once()
    hits = [p for e, p in events if e == "zap"]
    assert hits and hits[0]["reason"] == "SL"


async def test_sl_wick_guard_requires_confirmation(tmp_path):
    """A single -SL% PnL reading must NOT zap the position; it must wait for the
    configured number of consecutive confirmations (the Dinger false-SL wick)."""
    import time as _t

    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    # require 2 consecutive confirmations; first scan hits SL but must not fire
    settings = make_settings(tmp_path, sl_confirm_scans=2, sl_confirm_window_sec=60)
    api = FakeAPI([make_position(pnl_pct=-8.0)])
    monitor = Monitor(api, store, settings, notify)
    await monitor.scan_once()
    assert not [p for e, p in events if e == "zap"], "must not fire on first reading"

    # second scan: still below SL -> counter reaches 2 -> fires
    await monitor.scan_once()
    hits = [p for e, p in events if e == "zap"]
    assert hits and hits[0]["reason"] == "SL"


async def test_sl_wick_guard_resets_on_recovery(tmp_path):
    """If PnL recovers above the SL level, the pending confirm counter resets."""
    import time as _t

    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    settings = make_settings(tmp_path, sl_confirm_scans=2, sl_confirm_window_sec=60)
    # scan 1: hits SL (counter -> 1)
    api = FakeAPI([make_position(pnl_pct=-8.0)])
    monitor = Monitor(api, store, settings, notify)
    await monitor.scan_once()
    assert not [p for e, p in events if e == "zap"]

    # scan 2: PnL recovered -> resets counter, no fire
    api._positions = [make_position(pnl_pct=2.0)]
    await monitor.scan_once()
    assert not [p for e, p in events if e == "zap"], "recovery must reset the counter"


async def test_no_duplicate_trigger(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    settings = make_settings(tmp_path)
    api = FakeAPI([make_position(pnl_pct=15.0)])
    m = Monitor(api, store, settings, notify)
    await m.scan_once()
    await m.scan_once()
    assert sum(1 for e, _ in events if e == "zap") == 1


async def test_sl_onchain_dispute_blocks_close(tmp_path):
    """When on-chain state disputes the API loss, the SL must NOT actually close
    the position (the Dinger case: API said -16%, on-chain was profitable)."""
    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5})
    events = []
    calls = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    class _Ex:
        async def zap_out(self, pos):
            calls.append(("zap_out", pos.position_address))
            return type("P", (), {"ok": True, "error": None})()

    settings = make_settings(
        tmp_path, auto_zap_dry_run=False, sl_confirm_scans=1, sl_confirm_window_sec=60
    )
    api = FakeAPI([make_position(pnl_pct=-8.0)])
    monitor = Monitor(api, store, settings, notify, zap_executor=_Ex())

    # on-chain verify says the loss is NOT real -> must not close
    async def fake_confirm(pos):
        return False
    monitor._confirm_sl_onchain = fake_confirm

    await monitor.scan_once()
    assert calls == [], "must NOT zap when on-chain disputes the api loss"


async def test_sl_onchain_confirm_allows_close(tmp_path):
    """When on-chain confirms the loss is real, the SL proceeds to close."""
    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5})
    calls = []

    class _Ex:
        async def zap_out(self, pos):
            calls.append(("zap_out", pos.position_address))
            return type("P", (), {"ok": True, "error": None})()

    async def _confirm(pos):
        return True
    monitor = Monitor(
        FakeAPI([make_position(pnl_pct=-8.0)]),
        store,
        make_settings(tmp_path, auto_zap_dry_run=False, sl_confirm_scans=1),
        None,
        zap_executor=_Ex(),
    )
    monitor._confirm_sl_onchain = _confirm
    await monitor.scan_once()
    assert ("zap_out", "p1") in calls, "must close when on-chain confirms the loss"


async def test_disabled_side_does_not_fire(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: None, SL_KEY: 5})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    api = FakeAPI([make_position(pnl_pct=30.0)])
    monitor = Monitor(api, store, make_settings(tmp_path), notify)
    await monitor.scan_once()
    assert not [p for e, p in events if e == "zap"]


async def test_price_sl_fires_below_range_edge(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {SL_EDGE_KEY: 10})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    api = FakeAPI([make_position(active_px=0.000086)])
    monitor = Monitor(api, store, make_settings(tmp_path), notify)
    await monitor.scan_once()
    hits = [p for e, p in events if e == "zap"]
    assert hits and hits[0]["reason"] == "SL_PRICE"


async def test_rebalance_fires_above_range(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {REBALANCE_KEY: True})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    api = FakeAPI([make_position(active_px=0.00037)])  # max=0.0003, *1.1=0.00033
    monitor = Monitor(api, store, make_settings(tmp_path), notify)
    await monitor.scan_once()
    hits = [p for e, p in events if e == "zap"]
    assert hits and hits[0]["reason"] == "REBALANCE"


async def test_rebalance_not_fired_within_window(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {REBALANCE_KEY: True})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    api = FakeAPI([make_position(active_px=0.00031)])  # below +10% of 0.0003
    monitor = Monitor(api, store, make_settings(tmp_path), notify)
    await monitor.scan_once()
    assert not [p for e, p in events if e == "zap"]


async def test_rebalance_not_fired_after_user_close(tmp_path):
    """A manually-closed position (user_closed) must NOT re-trigger rebalance even
    if the price is still above range — this is the regression where a manual
    zap-out was followed by an immediate rebalance attempt on a closed position."""
    store = Store(tmp_path / "state.json")
    store.set_position_state(
        "p1", {REBALANCE_KEY: True, USER_CLOSED_KEY: True}
    )
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    api = FakeAPI([make_position(active_px=0.00037)])  # max=0.0003, *1.1=0.00033
    monitor = Monitor(api, store, make_settings(tmp_path), notify)
    await monitor.scan_once()
    assert not [p for e, p in events if e == "zap"]


class FakeExecutor:
    def __init__(self):
        self.calls = []

    async def zap_out(self, pos):
        self.calls.append(("zap_out", pos.position_address))
        return type("P", (), {"ok": True, "error": None})()

    async def rebalance(self, pos, strategy="spot", bins=50, amount_sol=None):
        self.calls.append(("rebalance", pos.position_address, strategy, bins, amount_sol))


async def test_rebalance_calls_executor_rebalance_live(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set_position_state(
        "p1", {REBALANCE_KEY: True, "strategy": "bidask", "bins": 70, "last_amount_sol": 2.5}
    )
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    settings = make_settings(tmp_path, auto_zap_dry_run=False)
    api = FakeAPI([make_position(active_px=0.00037)])
    ex = FakeExecutor()
    monitor = Monitor(api, store, settings, notify, zap_executor=ex)
    await monitor.scan_once()
    hit = next((c for c in ex.calls if c[0] == "rebalance"), None)
    assert hit is not None
    assert hit[2] == "bidask" and hit[3] == 70
    assert hit[4] == 2.5, "rebalance must carry the original SOL amount (copy identically)"


async def test_dry_run_does_not_execute(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    settings = make_settings(tmp_path, auto_zap_dry_run=True)
    ex = FakeExecutor()
    api = FakeAPI([make_position(pnl_pct=12.0)])
    monitor = Monitor(api, store, settings, notify, zap_executor=ex)
    await monitor.scan_once()
    assert ex.calls == []
    assert any(e == "zap" for e, _ in events)


async def test_live_auto_executes_on_trigger(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    settings = make_settings(tmp_path, auto_zap_dry_run=False)
    ex = FakeExecutor()
    api = FakeAPI([make_position(pnl_pct=12.0)])
    monitor = Monitor(api, store, settings, notify, zap_executor=ex)
    await monitor.scan_once()
    assert ("zap_out", "p1") in ex.calls


class FakeOpenExecutor:
    def __init__(self):
        self.opened = []
        self.fail_next = 0

    async def open_position(self, **kw):
        if self.fail_next > 0:
            self.fail_next -= 1
            raise RuntimeError("open sim failed")
        self.opened.append(kw)
        return {"ok": True, "positions": ["newp"], "position": "newp"}


async def test_pending_reopen_queue_drains_on_success(tmp_path):
    import time
    from meteorabot.monitor import PENDING_KEY

    store = Store(tmp_path / "state.json")
    store.set(PENDING_KEY, {"oldp": {"pool": "pool", "amount_sol": 0.05, "strategy": "bidask", "bins": 70, "ts": int(time.time())}})
    ex = FakeOpenExecutor()
    api = FakeAPI([])
    monitor = Monitor(api, store, make_settings(tmp_path), None, zap_executor=ex)
    await monitor._drain_pending_reopens()
    assert ex.opened and ex.opened[0]["pool_address"] == "pool" and ex.opened[0]["amount_sol"] == 0.05
    assert (store.get(PENDING_KEY) or {}) == {}
    st = store.positions_state().get("newp") or {}
    assert st.get("strategy") == "bidask" and st.get("bins") == 70


async def test_pending_reopen_queue_keeps_retrying_on_failure(tmp_path):
    import time
    from meteorabot.monitor import PENDING_KEY

    store = Store(tmp_path / "state.json")
    store.set(PENDING_KEY, {"oldp": {"pool": "pool", "amount_sol": 0.05, "strategy": "spot", "bins": 50, "ts": int(time.time())}})
    ex = FakeOpenExecutor()
    ex.fail_next = 5
    api = FakeAPI([])
    monitor = Monitor(api, store, make_settings(tmp_path), None, zap_executor=ex)
    await monitor._drain_pending_reopens()
    assert (store.get(PENDING_KEY) or {}).get("oldp") is not None  # still queued


async def test_pending_reopen_expires_after_15min(tmp_path):
    import time

    from meteorabot.monitor import PENDING_KEY

    store = Store(tmp_path / "state.json")
    store.set(PENDING_KEY, {"oldp": {"pool": "pool", "amount_sol": 0.05, "ts": int(time.time()) - 901}})
    ex = FakeOpenExecutor()
    api = FakeAPI([])
    monitor = Monitor(api, store, make_settings(tmp_path), None, zap_executor=ex)
    await monitor._drain_pending_reopens()
    assert (store.get(PENDING_KEY) or {}) == {}
    assert ex.opened == []


async def test_stale_positions_pruned_after_grace(tmp_path):
    import time

    store = Store(tmp_path / "state.json")
    store.set("positions", {"stale_old": {"tp": 2, "missing_since": int(time.time()) - 31 * 60}})
    api = FakeAPI([])
    monitor = Monitor(api, store, make_settings(tmp_path), None)
    await monitor.scan_once()
    assert "stale_old" not in store.positions_state()


async def test_missing_positions_stamped_not_pruned_immediately(tmp_path):
    import time

    store = Store(tmp_path / "state.json")
    store.set("positions", {"ghost": {"tp": 2}})
    api = FakeAPI([])
    monitor = Monitor(api, store, make_settings(tmp_path), None)
    await monitor.scan_once()
    st = store.positions_state().get("ghost") or {}
    assert st.get("missing_since", 0) > 0  # stamped for grace, not dropped


async def test_live_positions_kept_and_seen_refreshed(tmp_path):
    import time

    store = Store(tmp_path / "state.json")
    store.set("positions", {"p1": {"tp": 2, "seen": 1}})
    api = FakeAPI([make_position()])
    monitor = Monitor(api, store, make_settings(tmp_path), None)
    await monitor.scan_once()
    st = store.positions_state().get("p1") or {}
    assert st.get("seen", 0) > 1
    assert "missing_since" not in st

async def test_auto_arm_unprotected_position(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set("automation", {"enabled": True, "paused": False, "tp": 6.0, "sl": 8.0, "rebalance": True, "compare": None})
    api = FakeAPI([make_position()])  # position p1 has no state
    monitor = Monitor(api, store, make_settings(tmp_path), None)
    await monitor.scan_once()
    st = store.positions_state().get("p1") or {}
    assert st.get("tp") == 6.0
    assert st.get("sl") == 8.0
    assert st.get("rebalance") is True


async def test_auto_arm_does_not_override_existing(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set("automation", {"enabled": True, "paused": False, "tp": 6.0, "sl": 8.0, "rebalance": True})
    store.set_position_state("p1", {TP_KEY: 3.0, SL_KEY: 4.0})
    api = FakeAPI([make_position()])
    monitor = Monitor(api, store, make_settings(tmp_path), None)
    await monitor.scan_once()
    st = store.positions_state().get("p1") or {}
    assert st.get("tp") == 3.0  # not overridden
    assert st.get("sl") == 4.0


async def test_no_sl_fire_during_settle_window(tmp_path):
    import time as _t

    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5, ARMED_AT_KEY: _t.time()})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    settings = make_settings(tmp_path, auto_zap_dry_run=False)
    ex = FakeExecutor()
    api = FakeAPI([make_position(pnl_pct=-8.0)])  # would trigger SL if settled
    monitor = Monitor(api, store, settings, notify, zap_executor=ex)
    await monitor.scan_once()
    assert ex.calls == []  # settle guard blocks the SL


async def test_no_sl_fire_on_impossible_pnl_before_settle(tmp_path):
    import time as _t

    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5, ARMED_AT_KEY: _t.time()})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    settings = make_settings(tmp_path, auto_zap_dry_run=False)
    ex = FakeExecutor()
    api = FakeAPI([make_position(pnl_pct=-100.0)])
    monitor = Monitor(api, store, settings, notify, zap_executor=ex)
    await monitor.scan_once()
    assert ex.calls == []  # -100% treated as unsettled


async def test_sl_fires_after_settle_window(tmp_path):
    import time as _t

    store = Store(tmp_path / "state.json")
    store.set_position_state("p1", {TP_KEY: 10, SL_KEY: 5, ARMED_AT_KEY: _t.time() - 200})
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    settings = make_settings(tmp_path, auto_zap_dry_run=False, sl_confirm_scans=1)
    ex = FakeExecutor()
    api = FakeAPI([make_position(pnl_pct=-8.0)])
    monitor = Monitor(api, store, settings, notify, zap_executor=ex)
    await monitor.scan_once()
    assert ("zap_out", "p1") in ex.calls  # settled -> SL fires


async def test_is_dead_coin_low_vol(tmp_path, monkeypatch):
    import httpx

    async def fake_get(self, path, **kwargs):
        return _FakeResp({"data": [{"high": 5, "low": 5}, {"high": 5, "low": 5}]})

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monitor = Monitor(FakeAPI([]), Store(tmp_path / "state.json"), make_settings(tmp_path), None)
    assert await monitor._is_dead_coin("pool") is True


async def test_is_dead_coin_high_vol_not_dead(tmp_path, monkeypatch):
    import httpx

    async def fake_get(self, path, **kwargs):
        return _FakeResp({"data": [{"high": 5, "low": 4.5}, {"high": 5.4, "low": 4.4}]})

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monitor = Monitor(FakeAPI([]), Store(tmp_path / "state.json"), make_settings(tmp_path), None)
    assert await monitor._is_dead_coin("pool") is False


async def test_oor_stale_closes_after_duration(tmp_path):
    import time as _t

    store = Store(tmp_path / "state.json")
    # position out of range (active price below min), armed long ago
    store.set_position_state(
        "p1", {REBALANCE_KEY: True, ARMED_AT_KEY: _t.time() - 200, OOR_SINCE_KEY: _t.time() - 400},
    )
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    settings = make_settings(tmp_path, auto_zap_dry_run=False, oor_exit_min_sec=300)
    ex = FakeExecutor()
    api = FakeAPI([make_position(active_px=0.00005)])  # below min 0.0001 -> OOR
    monitor = Monitor(api, store, settings, notify, zap_executor=ex)
    # force low volatility -> dead coin
    async def _dead(pool):
        return True
    monitor._is_dead_coin = _dead
    await monitor.scan_once()
    assert ("zap_out", "p1") in ex.calls


async def test_resolve_strategy_preserves_bidask(tmp_path):
    from meteorabot.monitor import Monitor as M
    store = Store(tmp_path / "state.json")
    store.set("automation", {"strategy": "bidask", "bins": 70})
    # stored state has strategy -> use it
    assert M(FakeAPI([]), store, make_settings(tmp_path))._resolve_strategy({"strategy": "bidask"}) == "bidask"
    # missing strategy -> fall back to automation config (bidask), NOT spot
    assert M(FakeAPI([]), store, make_settings(tmp_path))._resolve_strategy({}) == "bidask"


async def test_resolve_strategy_falls_back_to_spot_when_unset(tmp_path):
    from meteorabot.monitor import Monitor as M
    store = Store(tmp_path / "state.json")
    store.set("automation", {})  # no strategy configured
    assert M(FakeAPI([]), store, make_settings(tmp_path))._resolve_strategy({}) == "spot"


async def test_engine_enabled_default_true(tmp_path):
    store = Store(tmp_path / "state.json")
    assert store.get("engine_enabled", True) is True
    m = Monitor(FakeAPI([]), store, make_settings(tmp_path))
    assert m._engine_on() is True


async def test_engine_toggle_off_gates_scan(tmp_path):
    from meteorabot.monitor import Monitor as M

    store = Store(tmp_path / "state.json")
    store.set("engine_enabled", False)
    api = FakeAPI([make_position(pnl_pct=12.0)])
    settings = make_settings(tmp_path, auto_zap_dry_run=False)
    ex = FakeExecutor()
    m = M(api, store, settings, None, zap_executor=ex)
    assert m._engine_on() is False
    # scan_once would still fire if called directly, but run_forever gates it.
    # Verify the flag prevents execution when the loop checks it:
    # simulate: engine off -> skip
    assert not m._engine_on()


async def test_rebalance_reopen_consumes_rebal_flag(tmp_path):
    """After a rebalance re-opens, the new position must have used.rebal=True so
    it cannot immediately re-trigger rebalance (prevents close/reopen loops), and
    a rebal_fired_at cooldown timestamp must be recorded so it CAN re-arm later."""
    import time as _t

    store = Store(tmp_path / "state.json")
    store.set_position_state("oldp", {REBALANCE_KEY: True, "strategy": "bidask", "bins": 70})
    m = Monitor(FakeAPI([]), store, make_settings(tmp_path), None)
    m._copy_protections_to(
        None,
        {"strategy": "bidask", "bins": 70, REBALANCE_KEY: True},
        ["newp"],
        used_extra={"rebal": True},
    )
    st = store.positions_state().get("newp") or {}
    assert st.get("used", {}).get("rebal") is True
    assert st.get("rebal_fired_at"), "expected a cooldown timestamp on the re-opened position"


async def test_rebalance_arms_again_after_cooldown(tmp_path):
    """A rebalanced position must fire AGAIN once the cooldown expires and the
    price is still above range — the regression that made rebalance one-shot."""
    import time as _t

    store = Store(tmp_path / "state.json")
    # position was rebalanced 2 hours ago (cooldown default 60 min already expired)
    store.set_position_state(
        "p1",
        {REBALANCE_KEY: True, REBAL_FIRED_AT_KEY: _t.time() - 120 * 60},
    )
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    api = FakeAPI([make_position(active_px=0.00037)])  # max=0.0003, *1.1=0.00033
    monitor = Monitor(api, store, make_settings(tmp_path), notify)
    await monitor.scan_once()
    hits = [p for e, p in events if e == "zap"]
    assert hits and hits[0]["reason"] == "REBALANCE"


async def test_rebalance_suppressed_within_cooldown(tmp_path):
    """A recent rebalance (within cooldown) must NOT re-fire, even if price is
    still above range."""
    import time as _t

    store = Store(tmp_path / "state.json")
    store.set_position_state(
        "p1",
        {REBALANCE_KEY: True, REBAL_FIRED_AT_KEY: _t.time() - 10 * 60},  # 10 min ago
    )
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    api = FakeAPI([make_position(active_px=0.00037)])  # max=0.0003, *1.1=0.00033
    monitor = Monitor(api, store, make_settings(tmp_path), notify)
    await monitor.scan_once()
    assert not [p for e, p in events if e == "zap"]


class FakeSkippedExecutor:
    def __init__(self):
        self.calls = []

    async def zap_out(self, pos):
        raise AssertionError("zap_out must not be called on a skipped rebalance")

    async def rebalance(self, pos, strategy="spot", bins=50, amount_sol=None):
        self.calls.append("rebalance")
        return {
            "ok": False,
            "error": "reopen disabled; rebalance skipped — position kept",
            "skipped": True,
        }


async def test_rebalance_skipped_keeps_position_and_consumes_trigger(tmp_path):
    """When the executor skips a rebalance (reopen disabled), the position must
    keep its capital, the trigger must be consumed (no per-scan nagging), no PnL
    close is booked, and the notifier is told it was a skip not a failure."""
    import time as _t

    store = Store(tmp_path / "state.json")
    store.set_position_state(
        "p1", {REBALANCE_KEY: True, ARMED_AT_KEY: _t.time() - 200}
    )
    events = []

    async def notify(monitor, event, payload):
        events.append((event, payload))

    settings = make_settings(tmp_path, auto_zap_dry_run=False)
    api = FakeAPI([make_position(active_px=0.00037)])  # above +10% of max range
    ex = FakeSkippedExecutor()
    monitor = Monitor(api, store, settings, notify, zap_executor=ex)
    await monitor.scan_once()

    st = store.positions_state()["p1"]
    assert st.get("used", {}).get("rebal") is True, "trigger must be consumed"
    assert store.get("pnl") is None, "no close must be booked for a skip"
    zap_results = [p for e, p in events if e == "zap_result"]
    assert zap_results, "expected a zap_result notification"
    assert zap_results[0]["ok"] is False
    assert zap_results[0]["skipped_rebalance"] is True
    assert "reopen disabled" in (zap_results[0]["error"] or "")


async def test_fast_pass_rebalance_bypasses_stale_pnl_guard(tmp_path):
    """The fast price pass must trigger a rebalance on a freshly-opened position
    even while the data API still reports an impossible 100% PnL (unsettled) —
    this is the Truth-coin case where rebalance 'never fired' because _check_pos
    bailed on the stale-PnL guard."""
    import time as _t

    store = Store(tmp_path / "state.json")
    # Armed just now (<90s settle guard) AND API reports 100% PnL.
    store.set_position_state(
        "p1", {REBALANCE_KEY: True, ARMED_AT_KEY: _t.time() - 10}
    )
    events = []
    calls = []

    class _Ex:
        async def rebalance(self, pos, strategy="spot", bins=50, amount_sol=None):
            calls.append(("rebalance", strategy, bins, amount_sol))
            return {"ok": True, "positions": ["NEWP"]}

    monitor = Monitor(
        FakeAPI([]), store, make_settings(tmp_path, auto_zap_dry_run=False), None,
        zap_executor=_Ex(),
    )
    pos = make_position(active_px=0.00037, pnl_pct=100.0)  # stale 100% PnL
    # _check_pos with skip_guards=True (what _fast_price_pass does) must NOT
    # skip on the settle/100%-PnL guards and must run the rebalance.
    await monitor._check_pos(pos, skip_guards=True)
    assert calls, "rebalance must run despite stale 100% PnL + fresh settle window"
    assert calls[0][0] == "rebalance"

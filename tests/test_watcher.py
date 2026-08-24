from __future__ import annotations

from pathlib import Path

from meteorabot.config import Settings
from meteorabot.models import Position
from meteorabot.store import Store
from meteorabot.watcher import PositionWatcher


def make_settings(tmp_path, **kwargs):
    defaults = dict(wallet_address="wallet", watcher_interval_sec=60)
    defaults.update(kwargs)
    return Settings(**defaults)


class FakeAPI:
    def __init__(self, pools=None, positions=None):
        self._pools = pools or []
        self._positions = positions or []

    async def open_portfolio(self, user):
        from meteorabot.models import PoolSummary
        pools = self._pools
        if not pools and self._positions:
            pools = [PoolSummary(pool_address=self._positions[0].pool_address)]
        return pools, None

    async def open_positions_for_pool(self, pool, user):
        return [p for p in self._positions if p.pool_address == pool]


class FakeExecutor:
    def __init__(self):
        self.closed = []
        self._ok = True

    async def zap_out(self, pos):
        self.closed.append(pos.position_address)
        return type("P", (), {"ok": True, "error": None})()


def make_pos(addr, pool, lo=-10, hi=10):
    return Position(
        position_address=addr,
        pool_address=pool,
        lower_bin_id=lo,
        upper_bin_id=hi,
    )


async def test_drained_shell_closed(tmp_path, monkeypatch):
    store = Store(Path(tmp_path) / "state.json")
    api = FakeAPI(positions=[make_pos("DRAINED", "POOL1")])
    ex = FakeExecutor()
    watcher = PositionWatcher(make_settings(tmp_path), store, api, ex)

    async def fake_shares(self, addr, pool):
        return 0  # drained

    monkeypatch.setattr(PositionWatcher, "_onchain_shares", fake_shares)
    await watcher.reconcile_live()
    assert "DRAINED" in ex.closed


async def test_funded_shell_not_closed(tmp_path, monkeypatch):
    store = Store(Path(tmp_path) / "state.json")
    api = FakeAPI(positions=[make_pos("FUNDED", "POOL1")])
    ex = FakeExecutor()
    watcher = PositionWatcher(make_settings(tmp_path), store, api, ex)

    async def fake_shares(self, addr, pool):
        return 12345  # has liquidity

    monkeypatch.setattr(PositionWatcher, "_onchain_shares", fake_shares)
    await watcher.reconcile_live()
    assert "FUNDED" not in ex.closed


async def test_ghost_state_pruned(tmp_path):
    from pathlib import Path

    store = Store(Path(tmp_path) / "state.json")
    store.set("positions", {"GHOSTPOS": {"tp": 2, "missing_since": 1000}})
    api = FakeAPI(positions=[make_pos("REAL", "POOL1")])
    ex = FakeExecutor()
    watcher = PositionWatcher(make_settings(tmp_path), store, api, ex)
    await watcher.reconcile_live()
    assert "GHOSTPOS" not in store.positions_state()
    assert "REAL" not in store.positions_state()  # not tracked, not ghost timing out


async def test_watcher_respects_engine_off(tmp_path):
    from pathlib import Path

    store = Store(Path(tmp_path) / "state.json")
    store.set("engine_enabled", False)
    api = FakeAPI(positions=[])
    ex = FakeExecutor()
    w = PositionWatcher(make_settings(tmp_path), store, api, ex)
    assert w._store_engine_on() is False


async def test_reconciler_respects_engine_off(tmp_path):
    from meteorabot.reconciler import Reconciler

    store = Store(Path(tmp_path) / "state.json")
    store.set("engine_enabled", False)
    r = Reconciler(make_settings(tmp_path), store, FakeAPI())
    assert r._store_engine_on() is False


async def test_external_close_recorded_on_ghost_prune(tmp_path):
    """A tracked position that vanished on-chain without a bot close (the user
    closed it manually in Meteora) must be recorded as an external close so the
    reconciler does NOT flag it as DEPLOY_MISSING."""
    store = Store(Path(tmp_path) / "state.json")
    store.set("positions", {"GHOSTPOS": {"tp": 2, "pool": "POOL1", "missing_since": 1000}})
    api = FakeAPI(positions=[])  # nothing open on-chain
    ex = FakeExecutor()
    watcher = PositionWatcher(make_settings(tmp_path), store, api, ex)
    await watcher.reconcile_live()
    assert "GHOSTPOS" not in store.positions_state()
    closes = [
        r for r in store.exec_log()
        if r.get("type") == "close" and r.get("reason") == "external"
        and r.get("position") == "GHOSTPOS"
    ]
    assert closes, "expected an external-close ledger record for the manually-closed position"

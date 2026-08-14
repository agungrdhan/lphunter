from __future__ import annotations

from meteorabot.config import Settings
from meteorabot.reconciler import Reconciler
from meteorabot.store import Store


def make_settings(tmp_path, **kwargs):
    defaults = dict(wallet_address="wallet", reconcile_interval_sec=60)
    defaults.update(kwargs)
    return Settings(**defaults)


def make_open_pos(addr, pool):
    from meteorabot.models import Position

    return Position(position_address=addr, pool_address=pool, total_deposit=5.0)


class FakeAPI:
    def __init__(self, pools=None, positions=None):
        self._pools = pools or []
        self._positions = positions or []

    async def open_portfolio(self, user):
        return self._pools, None

    async def open_positions_for_pool(self, pool, user):
        return [p for p in self._positions if p.pool_address == pool]


def make_pool(addr):
    from meteorabot.models import PoolSummary

    return PoolSummary(pool_address=addr)


async def test_deploy_missing_detected(tmp_path):
    store = Store(tmp_path / "state.json")
    store.record_execution({
        "ts": 9999999999, "type": "deploy", "reason": "autofarm",
        "position": "POSABC", "pool": "POOL1", "ok": True,
    })
    api = FakeAPI(pools=[], positions=[])  # no on-chain position
    recon = Reconciler(make_settings(tmp_path), store, api)
    findings = await recon.reconcile()
    assert any(f["code"] == "DEPLOY_MISSING" for f in findings)


async def test_deploy_unarmed_detected(tmp_path):
    store = Store(tmp_path / "state.json")
    store.record_execution({
        "ts": 9999999999, "type": "deploy", "reason": "autofarm",
        "position": "POSABC", "pool": "POOL1", "ok": True,
    })
    # position exists on-chain but has no arm state
    api = FakeAPI(pools=[make_pool("POOL1")], positions=[make_open_pos("POSABC", "POOL1")])
    recon = Reconciler(make_settings(tmp_path), store, api)
    findings = await recon.reconcile()
    assert any(f["code"] == "DEPLOY_UNARMED" for f in findings)


async def test_duplicate_position_detected(tmp_path):
    store = Store(tmp_path / "state.json")
    api = FakeAPI(
        pools=[make_pool("POOL1")],
        positions=[make_open_pos("A", "POOL1"), make_open_pos("B", "POOL1")],
    )
    recon = Reconciler(make_settings(tmp_path), store, api)
    findings = await recon.reconcile()
    assert any(f["code"] == "DUPLICATE_POSITION" for f in findings)


async def test_findings_persisted(tmp_path):
    store = Store(tmp_path / "state.json")
    store.record_execution({
        "ts": 9999999999, "type": "deploy", "reason": "autofarm",
        "position": "POSABC", "pool": "POOL1", "ok": True,
    })
    api = FakeAPI(pools=[], positions=[])
    recon = Reconciler(make_settings(tmp_path), store, api)
    await recon.reconcile()
    assert any(f["code"] == "DEPLOY_MISSING" for f in store.findings())

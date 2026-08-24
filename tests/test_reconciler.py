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


async def test_reopen_dropped_deduped_within_batch(tmp_path):
    """Three identical rebalance ledger records for one position must produce a
    SINGLE REOPEN_DROPPED finding in one pass (not 3 duplicate notifications)."""
    import time as _t

    store = Store(tmp_path / "state.json")
    now = int(_t.time())
    for _ in range(3):
        store.record_execution({
            "ts": now, "type": "rebalance", "reason": "REBALANCE",
            "position": "POSA", "pool": "POOLX", "ok": False,
            "queued_reopen": True, "reopened": False,
        })
    api = FakeAPI(pools=[], positions=[])  # pool empty
    recon = Reconciler(make_settings(tmp_path), store, api)
    await recon.reconcile()
    reopens = [f for f in store.findings() if f["code"] == "REOPEN_DROPPED"]
    assert len(reopens) == 1, f"expected exactly 1 REOPEN_DROPPED stored, got {len(reopens)}"


async def test_reopen_dropped_not_flagged_if_reopened_later(tmp_path):
    """A rebalance that closed + queued a reopen must NOT be flagged REOPEN_DROPPED
    if a later deploy record shows the pool got reopened (the reopen eventually
    landed)."""
    import time as _t

    store = Store(tmp_path / "state.json")
    now = int(_t.time())
    # close + queued reopen at T
    store.record_execution({
        "ts": now, "type": "rebalance", "reason": "REBALANCE",
        "position": "POSA", "pool": "POOLX", "ok": False,
        "queued_reopen": True, "reopened": False,
    })
    # reopen landed shortly after
    store.record_execution({
        "ts": now + 60, "type": "deploy", "reason": "reopen_drain",
        "position": "POSB", "pool": "POOLX", "ok": True,
    })
    api = FakeAPI(pools=[], positions=[])  # pool empty right now (already closed later? no)
    recon = Reconciler(make_settings(tmp_path), store, api)
    findings = await recon.reconcile()
    assert not [f for f in findings if f["code"] == "REOPEN_DROPPED"], (
        "must not flag a reopen that later landed"
    )


async def test_external_close_not_flagged_deploy_missing(tmp_path):
    """A deploy whose position the USER closed manually in Meteora (recorded as an
    external close) must NOT be flagged DEPLOY_MISSING."""
    import time as _t

    store = Store(tmp_path / "state.json")
    now = int(_t.time())
    store.record_execution({
        "ts": now - 120, "type": "deploy", "reason": "autofarm",
        "position": "POSA", "pool": "POOL1", "ok": True,
    })
    # watcher recorded the external close shortly after
    store.record_execution({
        "ts": now - 60, "type": "close", "reason": "external",
        "position": "POSA", "pool": "POOL1", "ok": True,
    })
    api = FakeAPI(pools=[], positions=[])  # position gone (user closed it)
    recon = Reconciler(make_settings(tmp_path), store, api)
    findings = await recon.reconcile()
    assert not [f for f in findings if f["code"] == "DEPLOY_MISSING"], (
        "manual external close must not be flagged as a missing deploy"
    )

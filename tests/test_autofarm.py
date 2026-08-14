from __future__ import annotations

import httpx

from meteorabot.autofarm import AutoFarm
from meteorabot.config import Settings
from meteorabot.store import Store


def make_settings(tmp_path, **kwargs):
    defaults = dict(wallet_address="wallet", automation_interval_sec=60)
    defaults.update(kwargs)
    return Settings(**defaults)


SOL = "So11111111111111111111111111111111111111112"


class _FakeResp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class FakeAPI:
    def __init__(self, positions=None):
        self._positions = positions or []

    async def all_open_positions(self, user):
        return list(self._positions), [], None


class FakeExecutor:
    def __init__(self):
        self.opened = []

    async def open_position(self, **kw):
        self.opened.append(kw)
        return {"ok": True, "positions": ["newp"], "position": "newp"}


class FakeGmgn:
    def __init__(self):
        self.enabled = False

    async def aclose(self):
        pass


def make_pos(token_mint, addr="p1", pool="pool1"):
    from meteorabot.models import Position

    return Position(
        position_address=addr,
        pool_address=pool,
        token_x="TOK",
        token_y="SOL",
        token_x_mint=token_mint,
        token_y_mint=SOL,
    )


def make_pool(addr, mint, name="poolname"):
    return {
        "address": addr,
        "name": name,
        "token_x": {"address": mint, "symbol": "TOK"},
        "token_y": {"address": SOL, "symbol": "SOL"},
    }


async def test_same_token_different_pool_is_skipped(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set(
        "automation",
        {"enabled": True, "paused": False, "total_budget": 1.0, "max_positions": 5, "budget_per_position": 0.1, "sources": []},
    )
    cfg = None  # unused

    api = FakeAPI([])

    class Farm(AutoFarm):
        async def _candidates(self, cfg):
            # same token X, two different pools/fee tiers
            return [
                make_pool("poolA", "TOKENX"),
                make_pool("poolB", "TOKENX"),
            ]

    ex = FakeExecutor()
    farm = Farm(make_settings(tmp_path), store, api, ex, FakeGmgn())
    # pretend TOKENX is already open in poolOther
    api._positions = [make_pos("TOKENX", addr="popen", pool="poolOther")]
    await farm.scan_once()
    assert ex.opened == []  # must NOT open TOKENX again


async def test_different_token_opens(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set(
        "automation",
        {"enabled": True, "paused": False, "total_budget": 1.0, "max_positions": 5, "budget_per_position": 0.1, "sources": []},
    )
    api = FakeAPI([])

    class Farm(AutoFarm):
        async def _candidates(self, cfg):
            return [make_pool("poolA", "TOKENX")]

    ex = FakeExecutor()
    farm = Farm(make_settings(tmp_path), store, api, ex, FakeGmgn())
    # nothing open -> should open TOKENX
    await farm.scan_once()
    assert len(ex.opened) == 1


def _pool(mint, step, vol24h, fee=0.5):
    return {
        "address": f"pool_{mint}_{step}",
        "name": f"{mint}SOL",
        "pool_config": {"bin_step": step, "base_fee_pct": fee},
        "volume": {"24h": vol24h},
        "token_x": {"address": mint, "symbol": "TOK"},
        "token_y": {"address": SOL, "symbol": "SOL"},
    }


async def test_best_pool_picks_highest_24h_vol_within_bin_range(tmp_path, monkeypatch):
    # mimic the datapi: return all pools for the mint
    pools = [
        _pool("TOK", 100, 2_900_000),  # best (bin 100, 2.9M) -> chosen
        _pool("TOK", 50, 9_000_000),   # highest vol but bin 50 -> excluded
        _pool("TOK", 125, 600_000),
    ]

    async def fake_get(self, path, **kwargs):
        return _FakeResp({"data": pools})

    store = Store(tmp_path / "state.json")
    farm = AutoFarm(make_settings(tmp_path), store, FakeAPI([]), FakeExecutor(), FakeGmgn())
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    best = await farm._best_pool_for_mint("TOK")
    assert best["address"] == "pool_TOK_100"
    assert best["pool_config"]["bin_step"] == 100


async def test_best_pool_none_when_no_pool_in_bin_range(tmp_path, monkeypatch):
    pools = [_pool("TOK", 50, 9_000_000), _pool("TOK", 160, 3_000_000)]

    async def fake_get(self, path, **kwargs):
        return _FakeResp({"data": pools})

    store = Store(tmp_path / "state.json")
    farm = AutoFarm(make_settings(tmp_path), store, FakeAPI([]), FakeExecutor(), FakeGmgn())
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    assert await farm._best_pool_for_mint("TOK") is None


async def test_best_pool_handles_mint_on_token_y_side(tmp_path, monkeypatch):
    pools = [_pool("TOK", 80, 500_000), _pool("TOK", 100, 1_200_000)]

    async def fake_get(self, path, **kwargs):
        params = kwargs.get("params") or {}
        data = pools if "token_y=" in str(params.get("filter_by", "")) else []
        return _FakeResp({"data": data})

    store = Store(tmp_path / "state.json")
    farm = AutoFarm(make_settings(tmp_path), store, FakeAPI([]), FakeExecutor(), FakeGmgn())
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    best = await farm._best_pool_for_mint("TOK")
    assert best["address"] == "pool_TOK_100"


async def test_recent_pool_recorded_and_skipped(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set("automation", {"enabled": True, "paused": False, "total_budget": 1.0, "max_positions": 5, "budget_per_position": 0.1, "sources": []})
    api = FakeAPI([])

    class Farm(AutoFarm):
        async def _candidates(self, cfg):
            return [make_pool("poolA", "TOKENX"), make_pool("poolB", "TOKENY")]

    ex = FakeExecutor()
    farm = Farm(make_settings(tmp_path), store, api, ex, FakeGmgn())
    # open TOKENX in poolA
    await farm.scan_once()
    assert len(ex.opened) == 1
    # simulate indexer still lagging (open positions not yet visible)
    api._positions = []
    farm._record_open("poolA")
    await farm.scan_once()
    # poolA must be skipped (recent indexer-lag guard) -> opens poolB
    assert len(ex.opened) == 2
    assert ex.opened[1]["pool_address"] == "poolB"


async def test_recent_pool_guard_persists_across_instances(tmp_path):
    store = Store(tmp_path / "state.json")
    store.set("automation", {"enabled": True, "paused": False, "total_budget": 1.0, "max_positions": 5, "budget_per_position": 0.1, "sources": []})
    api = FakeAPI([])

    class Farm(AutoFarm):
        async def _candidates(self, cfg):
            return [make_pool("poolA", "TOKENZ")]

    f1 = Farm(make_settings(tmp_path), store, api, FakeExecutor(), FakeGmgn())
    f1._record_open("poolA")
    # new instance reads the same store -> still guarded
    f2 = Farm(make_settings(tmp_path), store, api, FakeExecutor(), FakeGmgn())
    recent = f2._load_recent_pools(now=100)
    assert "poolA" in recent


async def test_best_source_enforces_tvl(tmp_path, monkeypatch):
    from meteorabot.autofarm import AutoFarm
    import httpx

    sol = SOL
    low_tvl = {
        "address": "RISKPOOL", "name": "RISK-SOL", "tvl": 5000.0, "created_at": 1,
        "token_x": {"address": "RISKMINT", "symbol": "RISK"},
        "token_y": {"address": sol, "symbol": "SOL"},
    }

    async def fake_get(self, path, **kwargs):
        return _FakeResp({"data": [low_tvl]})

    store = Store(tmp_path / "state.json")
    farm = AutoFarm(make_settings(tmp_path), store, None, None, FakeGmgn())
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    cands = await farm._candidates({"sources": ["best"], "gmgn_vol_min": 0})
    # RISK has TVL 5000 < 10000 threshold -> must NOT be a candidate
    assert not any(c.get("address") == "RISKPOOL" for c in cands)

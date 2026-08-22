from __future__ import annotations

import time

from meteorabot.config import Settings
from meteorabot.discovery import DiscoveryScanner, format_new_pool_alert, format_volume_alert
from meteorabot.store import Store


class FakeResp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class FakeHttp:
    def __init__(self, pools=None, ohlcv_volume=0.0):
        self._pools = pools or []
        self._ohlcv_volume = ohlcv_volume
        self.calls = []

    async def get(self, path, params=None):
        self.calls.append((path, params))
        if path == "/pools":
            return FakeResp({"data": self._pools})
        if path.startswith("/pools/"):
            return FakeResp(
                {"data": [{"timestamp": 0, "volume": self._ohlcv_volume}]}
            )
        return FakeResp({"data": []})


class FakeGmgn:
    def __init__(self, vol5, enabled=True):
        self._vol5 = vol5
        self.enabled = enabled

    async def token_info(self, mint):
        return {"price": {"volume_5m": self._vol5}}

    def _num(self, d, *keys):
        for k in keys:
            v = d.get(k)
            if v in (None, ""):
                continue
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
        return 0.0

    async def aclose(self):
        pass


def make_settings(**kwargs):
    defaults = dict(
        wallet_address="w",
        discovery_enabled=True,
        discovery_interval_sec=60,
        volume_avg_per_min=150.0,
        volume_alert_top_n=5,
        volume_alert_cooldown_minutes=60,
        volume_gmgn_5m_min=75000.0,
        new_pool_tvl_threshold=10000.0,
        new_pool_fresh_minutes=30,
    )
    defaults.update(kwargs)
    return Settings(**defaults)


def pool(addr, name, tvl, created_at):
    return {
        "address": addr,
        "name": name,
        "tvl": tvl,
        "created_at": created_at,
        "token_x": {
            "address": f"TOKENMINT{addr}",
            "symbol": name.split("-")[0],
        },
        "token_y": {
            "address": "So11111111111111111111111111111111111111112",
            "symbol": "SOL",
        },
    }


async def test_new_pool_alert_flow(tmp_path):
    store = Store(tmp_path / "state.json")
    events = []

    async def notify(scout, event, payload):
        events.append((event, payload))

    now = int(time.time() * 1000)
    old = pool("AAAA", "OLD-OLD", 50000, now - 10 * 60 * 1000)
    new = pool("BBBB", "FRESH-NEW", 20000, now - 2 * 60 * 1000)

    http = FakeHttp(pools=[old])
    scout = DiscoveryScanner(make_settings(), store, notify, http=http)
    await scout._cycle(bootstrap=True)
    assert events == []

    http._pools = [old, new]
    await scout._cycle(bootstrap=False)
    new_events = [(e, p) for e, p in events if e == "new_pool"]
    assert len(new_events) == 1
    assert new_events[0][1]["pool"]["address"] == "BBBB"

    seen = store.get("discovery_seen_pools", [])
    assert "BBBB" in seen


async def test_new_pool_grows_to_tvl_alerts(tmp_path):
    store = Store(tmp_path / "state.json")
    events = []

    async def notify(scout, event, payload):
        events.append((event, payload))

    now = int(time.time() * 1000)
    addr = "EEEE"
    low = pool(addr, "GROW-THING", 2000, now - 5 * 60 * 1000)  # below threshold
    http = FakeHttp(pools=[low])
    scout = DiscoveryScanner(make_settings(), store, notify, http=http)
    await scout._cycle(bootstrap=True)
    assert events == []

    http._pools = [{**low, "tvl": 20000}]  # grew above threshold within 2h
    await scout._cycle(bootstrap=False)
    assert sum(1 for e, _ in events if e == "new_pool") == 1

    await scout._cycle(bootstrap=False)  # must not re-notify
    assert sum(1 for e, _ in events if e == "new_pool") == 1


async def test_excluded_token_mint_not_notified(tmp_path):
    """A pool whose counterpart token is in EXCLUDE_TOKEN_MINTS must not trigger
    a new-pool alert (the PUMP exclusion case)."""
    store = Store(tmp_path / "state.json")
    events = []

    async def notify(scout, event, payload):
        events.append((event, payload))

    now = int(time.time() * 1000)
    fresh = pool("PPPP", "PUMP", 50000, now - 2 * 60 * 1000)
    fresh["token_x"] = {
        "address": "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn",
        "symbol": "PUMP",
    }
    http = FakeHttp(pools=[fresh])
    settings = make_settings(exclude_token_mints=("pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn",))
    scout = DiscoveryScanner(settings, store, notify, http=http)
    await scout._cycle(bootstrap=True)
    assert events == []

    await scout._cycle(bootstrap=False)
    assert not [e for e, _ in events if e == "new_pool"]


async def test_old_pool_not_alerted_after_bootstrap(tmp_path):
    store = Store(tmp_path / "state.json")
    events = []

    async def notify(scout, event, payload):
        events.append((event, payload))

    now = int(time.time() * 1000)
    old = pool("AAAA", "OLD-OLD", 50000, now - 10 * 60 * 1000)
    http = FakeHttp(pools=[old])
    settings = make_settings(new_pool_fresh_minutes=60)
    scout = DiscoveryScanner(settings, store, notify, http=http)
    await scout._cycle(bootstrap=True)
    http._pools = [pool("CCCC", "OLD2", 50000, now - 3 * 24 * 60 * 60 * 1000)]
    await scout._cycle(bootstrap=False)
    assert not [e for e, _ in events if e == "new_pool"]


async def test_new_pool_below_tvl_threshold_not_alerted(tmp_path):
    store = Store(tmp_path / "state.json")
    events = []

    async def notify(scout, event, payload):
        events.append((event, payload))

    now = int(time.time() * 1000)
    http = FakeHttp(pools=[])
    settings = make_settings(new_pool_tvl_threshold=10000.0)
    scout = DiscoveryScanner(settings, store, notify, http=http)
    await scout._cycle(bootstrap=True)
    http._pools = [pool("DDDD", "LOW-TVL", 500, now - 1 * 60 * 1000)]
    await scout._cycle(bootstrap=False)
    assert not [e for e, _ in events if e == "new_pool"]
    seen = store.get("discovery_seen_pools", [])
    assert "DDDD" in seen


async def test_volume_alert_and_dedupe(tmp_path):
    store = Store(tmp_path / "state.json")
    events = []

    async def notify(scout, event, payload):
        events.append((event, payload))

    settings = make_settings(
        volume_avg_per_min=20.0, volume_gmgn_5m_min=40000.0
    )
    http = FakeHttp(
        pools=[pool("P1", "HOT-ONE", 1000, 0), pool("P2", "COLD-DOG", 1000, 0)],
        ohlcv_volume=5000.0,
    )
    scout = DiscoveryScanner(
        settings, store, notify, http=http, gmgn=FakeGmgn(vol5=80000.0)
    )
    await scout._check_volume()
    vol = [p for e, p in events if e == "volume_alert"]
    assert len(vol) == 1
    names = [p["name"] for p in vol[0]["pools"]]
    assert "HOT-ONE" in names
    assert all(p["gmgn_vol5"] > 40000 for p in vol[0]["pools"])

    await scout._check_volume()
    assert sum(1 for e, _ in events if e == "volume_alert") == 1


async def test_volume_alert_silent_below_gmgn_gate(tmp_path):
    store = Store(tmp_path / "state.json")
    events = []

    async def notify(scout, event, payload):
        events.append((event, payload))

    settings = make_settings(volume_avg_per_min=20.0)
    http = FakeHttp(
        pools=[pool("P1", "HOT-ONE", 1000, 0)],
        ohlcv_volume=5000.0,
    )
    scout = DiscoveryScanner(
        settings, store, notify, http=http, gmgn=FakeGmgn(vol5=50000.0)
    )
    await scout._check_volume()
    assert not [e for e, _ in events if e == "volume_alert"]
    assert not store.get("discovery_volume_alerts", {})


async def test_volume_alert_silent_without_gmgn(tmp_path):
    store = Store(tmp_path / "state.json")
    events = []

    async def notify(scout, event, payload):
        events.append((event, payload))

    settings = make_settings(volume_avg_per_min=20.0)
    http = FakeHttp(
        pools=[pool("P1", "HOT-ONE", 1000, 0)],
        ohlcv_volume=5000.0,
    )
    scout = DiscoveryScanner(settings, store, notify, http=http)
    await scout._check_volume()
    assert not [e for e, _ in events if e == "volume_alert"]


def test_new_pool_format_uses_name_not_address():
    txt = format_new_pool_alert({"pool": pool("8JWSaabbccddeeffgghhiijjkkllmmnnooppqqrrssttuvvwxx", "SOL-BONK", 25000, int(time.time() * 1000))})
    assert "SOL-BONK" in txt
    assert "<b>" in txt and txt.startswith("<b>🆕")
    assert "8JWSaabbccddeeffgghhiijjkkllmmnnooppqqrrssttuvvwxx" not in txt


def test_volume_format_uses_name_not_address():
    txt = format_volume_alert(
        {
            "threshold": 150.0,
            "pools": [{"name": "SOL-USDC", "volume_5m": 88888.0, "tvl": 1000000.0, "address": "0fx0aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}],
        }
    )
    assert "SOL-USDC" in txt
    assert "<b>" in txt and "<b>📈" in txt
    assert "0fx0aaa" not in txt
from __future__ import annotations

from pathlib import Path

from meteorabot.ai_learning import AILearningEngine
from meteorabot.store import Store


def make_store(tmp_path) -> Store:
    return Store(Path(tmp_path) / "state.json")


def test_disabled_by_default(tmp_path):
    ai = AILearningEngine(make_store(tmp_path))
    assert ai.enabled() is False


def test_toggle(tmp_path):
    ai = AILearningEngine(make_store(tmp_path))
    ai.set_enabled(True)
    assert ai.enabled() is True
    ai.set_enabled(False)
    assert ai.enabled() is False


def test_records_outcome_and_gates_unprofitable_mint(tmp_path):
    ai = AILearningEngine(make_store(tmp_path))
    feat = {"mint": "TOKENX", "strategy": "bidask", "volatility": 2.0, "tvl": 1000}
    deploy = {"ts": 1, "type": "deploy", "position": "P", "pool": "POOL", "features": feat}
    # 8 losing trades on TOKENX
    for i in range(8):
        ai.record_outcome(deploy, "SL", -0.1)
    d = ai.evaluate("TOKENX", feat)
    assert d["allow"] is False
    assert "historically loses" in d["skip_reason"]


def test_allows_profitable_mint(tmp_path):
    ai = AILearningEngine(make_store(tmp_path))
    feat = {"mint": "GOOD", "strategy": "spot", "volatility": 2.0, "tvl": 1000}
    deploy = {"ts": 1, "type": "deploy", "position": "P", "pool": "POOL", "features": feat}
    for i in range(8):
        ai.record_outcome(deploy, "TP", 0.2)
    d = ai.evaluate("GOOD", feat)
    assert d["allow"] is True


def test_not_enough_samples_allows(tmp_path):
    ai = AILearningEngine(make_store(tmp_path))
    d = ai.evaluate("NEW", None)
    assert d["allow"] is True
    assert d["n"] == 0
"""Tests for the open-position post-confirm safety net.

Guarantee: once any chunk CONFIRMS on-chain, we must return success with the
confirmed position(s) and never retry/report a plain failure — so a caller can't
duplicate an already-created position (the Storm regression).
"""

from __future__ import annotations

from pathlib import Path

from solders.keypair import Keypair

from meteorabot.config import Settings
from meteorabot.dlmm_ix import TOKEN_PROGRAM_ID
from meteorabot.store import Store
from meteorabot.zapper import ZapOutExecutor, ZapOutError


def make_settings(tmp_path, **kwargs):
    defaults = dict(wallet_address="wallet", auto_zap_dry_run=True)
    defaults.update(kwargs)
    return Settings(**defaults)


def _bind_methods(ex, monkeypatch, **overrides):
    """Monkeypatch ZapOutExecutor helpers (class-level) so open_position runs fully offline."""
    import asyncio as _asyncio

    ex._op_lock = _asyncio.Lock()

    async def _pool_meta(self, pool_address):
        return {
            "token_x": {"address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"},
            "token_y": {"address": "So11111111111111111111111111111111111111112"},
        }

    async def _account_exists(self, client, address):
        return True

    async def _send_ata(self, client, keypair, owner, mint, program):
        return None

    async def _unwrap_sol(self, client, keypair, owner):
        return None

    async def _send_ix(self, client, keypair, owner, ixs, label=""):
        return None

    async def _wait_confirmation(self, client, sig):
        return None

    async def _verify_opened_funding(self, client, positions):
        return None

    async def _position_is_funded(self, addr):
        return True

    from solders.pubkey import Pubkey

    async def _pool_active_bin(self, client, lb_pair):
        return 0

    async def _bitmap_addr(self, client, lb_pair):
        return Pubkey.default()

    base = {
        "_pool_meta": _pool_meta,
        "_account_exists": _account_exists,
        "_send_ata": _send_ata,
        "_unwrap_sol": _unwrap_sol,
        "_send_ix": _send_ix,
        "_wait_confirmation": _wait_confirmation,
        "_verify_opened_funding": _verify_opened_funding,
        "_position_is_funded": _position_is_funded,
        "_pool_active_bin": _pool_active_bin,
        "_bitmap_addr": _bitmap_addr,
    }
    base.update(overrides)
    for name, fn in base.items():
        # class-level so it always resolves through the instance
        if hasattr(ex, name) and name in ex.__dict__:
            del ex.__dict__[name]
        monkeypatch.setattr(ZapOutExecutor, name, fn)

    # Monkeypatch solana AsyncClient so the chunk loop's sim/send/confirm are fake.
    async def fake_get_account_info(self, addr, commitment=None):
        from solders.pubkey import Pubkey as _PK

        class _Acc:
            lamports = 0
            owner = _PK.default()

        class _Val:
            value = _Acc()

        return _Val()

    async def fake_get_balance(self, addr, commitment=None):
        class _V:
            value = 10_000_000_000

        return _V()

    async def fake_get_latest_blockhash(self, commitment=None):
        from solders.hash import Hash

        class _V:
            value = type("B", (), {"blockhash": Hash.default()})()

        return _V()

    async def fake_simulate(self, tx, commitment=None):
        class _V:
            value = type("S", (), {"err": None})()

        return _V()

    async def fake_send_raw(self, tx, opts=None):
        return type("R", (), {"value": "sig"})()

    async def fake_statuses(self, sigs):
        return type("R", (), {"value": [type("E", (), {"err": None})()]})()

    from solana.rpc import async_api as solrpc

    monkeypatch.setattr(solrpc.AsyncClient, "get_account_info", fake_get_account_info)
    monkeypatch.setattr(solrpc.AsyncClient, "get_balance", fake_get_balance)
    monkeypatch.setattr(solrpc.AsyncClient, "get_latest_blockhash", fake_get_latest_blockhash)
    monkeypatch.setattr(solrpc.AsyncClient, "simulate_transaction", fake_simulate)
    monkeypatch.setattr(solrpc.AsyncClient, "send_raw_transaction", fake_send_raw)
    monkeypatch.setattr(solrpc.AsyncClient, "get_signature_statuses", fake_statuses)
    return ex


async def test_open_success_single_chunk(tmp_path, monkeypatch):
    ex = _bind_methods(ZapOutExecutor.__new__(ZapOutExecutor), monkeypatch)
    ex.settings = make_settings(tmp_path)
    ex._api = None
    ex._http = None
    ex._keypair = Keypair()
    ex._wallet_store = None
    res = await ex.open_position(
        pool_address="ARwi1S4DaiTG5DX7S4M4ZsrXqpMD1MrTmbu9ue2tpmEq", amount_sol=0.1, strategy="bidask", bins=70
    )
    assert res.get("ok") is True
    assert res.get("positions"), "expected a created position"


async def test_open_sim_zeroliquidity_retries_then_succeeds(tmp_path, monkeypatch):
    # First attempt: sim fails with 3007; retry re-fetches active bin and succeeds.
    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    ex.settings = make_settings(tmp_path)
    ex._api = None
    ex._http = None
    ex._keypair = Keypair()
    ex._wallet_store = None
    attempts = {"n": 0}
    async def _pool_active_bin(self, client, lb_pair):
        attempts["n"] += 1
        return 0
    _bind_methods(ex, monkeypatch, _pool_active_bin=_pool_active_bin)
    # Fail the FIRST open-deposit sim (2nd simulate call overall) with ZeroLiquidity;
    # the first simulate (wrap) passes. Retry should re-fetch active bin + succeed.
    sims = {"n": 0}
    async def fake_simulate(self, tx, commitment=None):
        sims["n"] += 1
        class _V:
            value = type("S", (), {"err": None})()
        if sims["n"] == 1:  # wrap sim: pass
            _V.value = type("S", (), {"err": None})()
        elif sims["n"] == 2:  # first open sim: ZeroLiquidity
            _V.value = type("S", (), {"err": "InstructionErrorCustom(3007)"})()
        else:  # retry open sim: pass
            _V.value = type("S", (), {"err": None})()
        return _V()
    from solana.rpc import async_api as solrpc
    monkeypatch.setattr(solrpc.AsyncClient, "simulate_transaction", fake_simulate)
    res = await ex.open_position(
        pool_address="ARwi1S4DaiTG5DX7S4M4ZsrXqpMD1MrTmbu9ue2tpmEq", amount_sol=0.1, strategy="bidask", bins=70
    )
    assert attempts["n"] >= 2, "expected a retry on ZeroLiquidity"
    assert res.get("ok") is True


async def test_post_confirm_failure_still_success(tmp_path, monkeypatch):
    """If chunk 1's poll times out but the position is funded on-chain, we must
    still return success (count it confirmed) and never report failure."""
    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    ex.settings = make_settings(tmp_path)
    ex._api = None
    ex._http = None
    ex._keypair = Keypair()
    ex._wallet_store = None
    funded_calls = {"n": 0}
    wait_calls = {"n": 0}
    async def _wait_confirmation(self, client, sig):
        wait_calls["n"] += 1
        if wait_calls["n"] >= 2:  # deposit confirm (the 1st is the WSOL wrap)
            raise ZapOutError("transaction did not confirm in time")
    async def _position_is_funded(self, addr):
        funded_calls["n"] += 1
        return True
    _bind_methods(ex, monkeypatch, _wait_confirmation=_wait_confirmation,
                  _position_is_funded=_position_is_funded)
    res = await ex.open_position(
        pool_address="ARwi1S4DaiTG5DX7S4M4ZsrXqpMD1MrTmbu9ue2tpmEq", amount_sol=0.1, strategy="bidask", bins=70
    )
    assert funded_calls["n"] >= 1, "expected the on-chain funded check to run"
    assert res.get("ok") is True, f"expected success despite poll timeout: {res}"
    assert res.get("positions")


async def test_rebalance_reopen_disabled_skips_close(tmp_path, monkeypatch):
    """When REBALANCE_REOPEN is disabled, rebalance must NOT close the position
    (closing first would strand the capital in SOL with no reopen path)."""
    import asyncio
    from meteorabot.models import Position, UnrealizedPnl

    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    ex.settings = make_settings(tmp_path, rebalance_reopen=False)
    ex._api = None
    ex._http = None
    ex._keypair = Keypair()
    ex._wallet_store = None
    ex._op_lock = asyncio.Lock()

    async def _pool_meta(self, pool_address):
        return {
            "token_x": {"address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "price": "1.0"},
            "token_y": {"address": "So11111111111111111111111111111111111111112", "price": "100.0"},
        }

    monkeypatch.setattr(ZapOutExecutor, "_pool_meta", _pool_meta)
    closed = {"n": 0}

    async def _zap_out(self, pos, on_progress=None):
        closed["n"] += 1
        return type("P", (), {"ok": True, "error": None})()

    monkeypatch.setattr(ZapOutExecutor, "zap_out", _zap_out)

    pos = Position(
        position_address="p1",
        pool_address="pool",
        token_x="TOAD",
        token_y="SOL",
        unrealized=UnrealizedPnl(balances=100.0),
    )
    res = await ex.rebalance(pos)
    assert res.get("ok") is False
    assert res.get("skipped") is True
    assert "reopen disabled" in (res.get("error") or "")
    assert closed["n"] == 0, "must NOT close the position when reopen is disabled"


async def test_rebalance_reopen_enabled_proceeds(tmp_path, monkeypatch):
    """With REBALANCE_REOPEN enabled, rebalance proceeds to close + reopen FRESH
    at the current price (must NOT reuse a contingent funded position)."""
    import asyncio
    from meteorabot.models import Position, TokenAmount, UnrealizedPnl

    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    ex.settings = make_settings(tmp_path, rebalance_reopen=True)
    ex._api = None
    ex._http = None
    ex._keypair = Keypair()
    ex._wallet_store = None
    ex._op_lock = asyncio.Lock()

    async def _pool_meta(self, pool_address):
        return {
            "token_x": {"address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "price": "1.0"},
            "token_y": {"address": "So11111111111111111111111111111111111111112", "price": "100.0"},
        }

    monkeypatch.setattr(ZapOutExecutor, "_pool_meta", _pool_meta)

    closed = {"n": 0}
    opened = {"n": 0}

    async def _zap_out(self, pos, on_progress=None):
        closed["n"] += 1
        # returns funds after close (sol_price=100, so 100 USD = 1.0 SOL)
        return type("P", (), {"ok": True, "error": None})()

    monkeypatch.setattr(ZapOutExecutor, "zap_out", _zap_out)

    async def _pool_volatility_pct(self, pool_address):
        return 5.0

    async def _open_position(self, amount_sol, pool_address, strategy="spot", bins=50, **kw):
        opened["n"] += 1
        return {"ok": True, "position": "NEWPOSITION0000000000000000000000000000000000000000", "positions": ["NEWPOSITION0000000000000000000000000000000000000000"]}

    monkeypatch.setattr(ZapOutExecutor, "_pool_volatility_pct", _pool_volatility_pct)
    monkeypatch.setattr(ZapOutExecutor, "open_position", _open_position)

    pos = Position(
        position_address="p1",
        pool_address="pool",
        token_x="TOAD",
        token_y="SOL",
        unrealized=UnrealizedPnl(
            balances=100.0,
            balance_token_x=TokenAmount(usd="0"),
            balance_token_y=TokenAmount(usd="100"),
        ),
    )
    res = await ex.rebalance(pos)
    assert res.get("ok") is True
    assert opened["n"] == 1, "rebalance must open a FRESH position (not reuse)"
    assert closed["n"] == 1


async def test_claim_close_zeroliquidity_recovers(tmp_path, monkeypatch):
    """claim/close reverting ZeroLiquidity (3007) on an already-drained position
    must NOT fail the zap-out: the shell is closed alone and the exit succeeds."""
    import asyncio
    from solders.pubkey import Pubkey as _PK
    from meteorabot.models import Position, UnrealizedPnl

    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    ex.settings = make_settings(tmp_path, rebalance_reopen=False, auto_zap_dry_run=False)
    ex._api = None
    ex._http = None
    ex._keypair = Keypair()
    ex._wallet_store = None
    ex._op_lock = asyncio.Lock()

    async def _pool_meta(self, pool_address):
        return {
            "token_x": {"address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "decimals": 6},
            "token_y": {"address": "So11111111111111111111111111111111111111112", "decimals": 9},
        }

    async def _account_exists(self, client, address):
        return True

    async def _send_ata(self, client, keypair, owner, mint, program):
        return None

    async def _unwrap_sol(self, client, keypair, owner):
        return None

    async def _wait_confirmation(self, client, sig):
        return None

    async def _account_balance(self, client, address):
        return 0

    async def _token_program(self, client, mint):
        return TOKEN_PROGRAM_ID

    async def _bitmap_addr(self, client, lb_pair):
        return _PK.default()

    async def _position_shares_empty(self, client, position):
        return True

    async def _zap_facts(self, pos, owner):
        return {"pnl_pct": 0.0, "token_swapped": True, "token_left": 0.0, "sol_balance": 0.1}

    labels = []

    async def _send_ix(self, client, keypair, owner, ixs, label=""):
        labels.append(label)
        if label == "claim/close":
            raise ZapOutError(
                "claim/close failed: TransactionErrorInstructionError((1, Tagged(InstructionErrorCustom(3007))))"
            )

    base = {
        "_pool_meta": _pool_meta,
        "_account_exists": _account_exists,
        "_send_ata": _send_ata,
        "_unwrap_sol": _unwrap_sol,
        "_wait_confirmation": _wait_confirmation,
        "_account_balance": _account_balance,
        "_token_program": _token_program,
        "_bitmap_addr": _bitmap_addr,
        "_position_shares_empty": _position_shares_empty,
        "_zap_facts": _zap_facts,
        "_send_ix": _send_ix,
    }
    for name, fn in base.items():
        monkeypatch.setattr(ZapOutExecutor, name, fn)

    pos = Position(
        position_address="ARwi1S4DaiTG5DX7S4M4ZsrXqpMD1MrTmbu9ue2tpmEq",
        pool_address="ARwi1S4DaiTG5DX7S4M4ZsrXqpMD1MrTmbu9ue2tpmEq",
        token_x="USDC",
        token_y="SOL",
        lower_bin_id=0,
        upper_bin_id=10,
        unrealized=UnrealizedPnl(balances=100.0),
    )
    plan = await ex.zap_out(pos)
    assert plan.ok, f"zap-out must succeed on drained position: {plan.error}"
    assert "claim/close" in labels
    assert "close_position" in labels, "expected the empty shell to be closed alone to recover rent"


async def test_open_guard_reuses_existing_position(tmp_path, monkeypatch):
    """Open_position must refuse to create a duplicate when a funded position
    already exists in the pool (the definitive anti-duplication backstop)."""
    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    ex.settings = make_settings(tmp_path)
    ex._api = None
    ex._http = None
    ex._keypair = Keypair()
    ex._wallet_store = None

    _bind_methods(ex, monkeypatch)
    # Simulate that the wallet already holds a funded position in the pool.
    existing = "EXISTINGPOSITION000000000000000000000000000000000000000"
    async def _existing_pool_position(self, pool_address):
        return existing
    monkeypatch.setattr(ZapOutExecutor, "_existing_pool_position", _existing_pool_position)

    res = await ex.open_position(
        pool_address="ARwi1S4DaiTG5DX7S4M4ZsrXqpMD1MrTmbu9ue2tpmEq",
        amount_sol=0.1, strategy="bidask", bins=70,
    )
    assert res.get("ok") is True
    assert res.get("reused") is True
    assert res.get("position") == existing


async def test_open_zeroliquidity_retries_single_position(tmp_path, monkeypatch):
    """Repeated ZeroLiquidity must retry by re-fetching the active bin WITHOUT
    widening beyond 70 bins — a widened retry used to split one open into
    multiple positions (the LPC duplicate regression)."""
    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    ex.settings = make_settings(tmp_path)
    ex._api = None
    ex._http = None
    ex._keypair = Keypair()
    ex._wallet_store = None
    _bind_methods(ex, monkeypatch)

    async def _pool_active_bin(self, client, lb_pair):
        return 1000

    monkeypatch.setattr(ZapOutExecutor, "_pool_active_bin", _pool_active_bin)

    from meteorabot import dlmm_ix as _ix

    mins = []
    orig = _ix.build_add_liquidity_by_strategy_one_side

    def _recording(*args, **kwargs):
        mins.append(kwargs.get("min_bin_id"))
        return orig(*args, **kwargs)

    monkeypatch.setattr(_ix, "build_add_liquidity_by_strategy_one_side", _recording)

    sims = {"n": 0}

    async def fake_simulate(self, tx, commitment=None):
        sims["n"] += 1
        class _V:
            value = type("S", (), {"err": None})()
        if sims["n"] == 1:  # wrap sim: pass
            _V.value = type("S", (), {"err": None})()
        elif sims["n"] == 2:  # 1st open sim: ZeroLiquidity
            _V.value = type("S", (), {"err": "InstructionErrorCustom(3007)"})()
        return _V()

    from solana.rpc import async_api as solrpc

    monkeypatch.setattr(solrpc.AsyncClient, "simulate_transaction", fake_simulate)

    res = await ex.open_position(
        pool_address="ARwi1S4DaiTG5DX7S4M4ZsrXqpMD1MrTmbu9ue2tpmEq",
        amount_sol=0.1, strategy="bidask", bins=70,
    )
    assert res.get("ok") is True, f"expected success after retry: {res}"
    assert len(res.get("positions", [])) == 1, "must create exactly ONE position"
    assert len(mins) >= 2, "expected a retry on ZeroLiquidity"
    # Retry must NOT widen: same width (same min_bin_id when active unchanged).
    assert mins[-1] == mins[0], "retry must keep a single-position width"


async def test_open_bin_slippage_retried(tmp_path, monkeypatch):
    """ExceededBinSlippage (3004) — a different active-bin-moved revert — must
    also be retried (refresh + widen) rather than treated as a fatal error."""
    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    ex.settings = make_settings(tmp_path)
    ex._api = None
    ex._http = None
    ex._keypair = Keypair()
    ex._wallet_store = None
    attempts = {"n": 0}

    async def _pool_active_bin(self, client, lb_pair):
        attempts["n"] += 1
        return 0

    _bind_methods(ex, monkeypatch, _pool_active_bin=_pool_active_bin)

    sims = {"n": 0}

    async def fake_simulate(self, tx, commitment=None):
        sims["n"] += 1
        class _V:
            value = type("S", (), {"err": None})()
        if sims["n"] == 1:  # wrap sim: pass
            _V.value = type("S", (), {"err": None})()
        elif sims["n"] == 2:  # 1st open sim: ExceededBinSlippage
            _V.value = type("S", (), {"err": "InstructionErrorCustom(3004)"})()
        return _V()

    from solana.rpc import async_api as solrpc

    monkeypatch.setattr(solrpc.AsyncClient, "simulate_transaction", fake_simulate)

    res = await ex.open_position(
        pool_address="ARwi1S4DaiTG5DX7S4M4ZsrXqpMD1MrTmbu9ue2tpmEq",
        amount_sol=0.1, strategy="bidask", bins=70,
    )
    assert attempts["n"] >= 2, "expected a retry on ExceededBinSlippage"
    assert res.get("ok") is True, f"expected success after slippage retry: {res}"


async def test_open_unconfirmed_is_retried_not_fatal(tmp_path, monkeypatch):
    """A tx that is released but never confirms (finality ambiguity) must be
    retried with a refreshed/widened range rather than reported as a hard failure
    — as long as nothing confirmed on-chain (no duplicate risk)."""
    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    ex.settings = make_settings(tmp_path)
    ex._api = None
    ex._http = None
    ex._keypair = Keypair()
    ex._wallet_store = None
    attempts = {"n": 0}

    async def _pool_active_bin(self, client, lb_pair):
        attempts["n"] += 1
        return 0

    _bind_methods(ex, monkeypatch, _pool_active_bin=_pool_active_bin)

    async def _position_is_funded(self, addr):
        # nothing actually landed on-chain -> the retry is safe (no duplicate)
        return False

    monkeypatch.setattr(ZapOutExecutor, "_position_is_funded", _position_is_funded)

    waits = {"n": 0}

    async def _wait_confirmation(self, client, sig):
        waits["n"] += 1
        # call 1 = WSOL wrap (must pass); call 2 = 1st open chunk never confirms
        if waits["n"] == 2:
            raise ZapOutError("transaction did not confirm in time")

    monkeypatch.setattr(ZapOutExecutor, "_wait_confirmation", _wait_confirmation)

    res = await ex.open_position(
        pool_address="ARwi1S4DaiTG5DX7S4M4ZsrXqpMD1MrTmbu9ue2tpmEq",
        amount_sol=0.1, strategy="bidask", bins=70,
    )
    assert attempts["n"] >= 2, "expected a retry after an unconfirmed deposit"
    assert waits["n"] >= 2, "expected a second deposit attempt"
    assert res.get("ok") is True, f"expected success after retry: {res}"
    assert res.get("positions"), "expected a confirmed position"

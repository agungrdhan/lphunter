from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import Transaction, VersionedTransaction
from solana.rpc.types import TxOpts

from .api import MeteoraAPI
from .config import Settings
from .dlmm_ix import (
    BPS_POSITION_TO_REMOVE,
    DLMM_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    associated_token_address,
    bin_array_bitmap_extension_pda,
    bin_array_pda,
    bin_array_ranges,
    bin_arrays_for_range,
    bin_id_to_bin_array_index,
    bin_range_chunks,
    build_claim_fee2,
    build_close_position2,
    build_create_ata,
    build_remove_liquidity_by_range2,
    reserve_pda,
)
from .formatting import token_name
from .models import Position

logger = logging.getLogger(__name__)

SOL_MINT = "So11111111111111111111111111111111111111112"

COMPUTE_BUDGET_PROGRAM = "ComputeBudget111111111111111111111111111111"
COMPUTE_UNIT_LIMIT_IX = 2


def _compute_limit_ix(units: int = 1_400_000):
    from solders.instruction import Instruction

    return Instruction(
        Pubkey.from_string(COMPUTE_BUDGET_PROGRAM),
        bytes([COMPUTE_UNIT_LIMIT_IX]) + (units & 0xFFFFFFFF).to_bytes(4, "little"),
        [],
    )


def _is_retryable_open(exc: Exception) -> bool:
    """True if an open should be retried with a refreshed/widened range.

    Covers the one-side strategy's active-bin-moved reverts (ZeroLiquidity
    3007/6007, ExceededBinSlippage 3004/6004) and the finality-ambiguous
    "transaction did not confirm in time" case. The caller only retries when
    nothing confirmed on-chain, so a retry can't duplicate a landed position.
    """
    s = str(exc)
    return any(
        tok in s
        for tok in ("3007", "6007", "ZeroLiquidity", "3004", "6004", "did not confirm in time")
    )


@dataclass
class ZapOutPlan:
    position: Position
    dry_run: bool
    steps: list[str] = field(default_factory=list)
    error: str | None = None
    facts: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None


class ZapOutError(Exception):
    pass


class SwapSkipped(ZapOutError):
    pass


class ZapOutExecutor:
    def __init__(
        self,
        settings: Settings,
        api: MeteoraAPI | None = None,
        wallet_store=None,
    ):
        self.settings = settings
        self._api = api or MeteoraAPI(base_url=settings.data_api_base)
        self._wallet_store = wallet_store
        self._keypair: Keypair | None = None
        self._keypair_for: str | None = None  # wallet name the cached keypair belongs to
        self._http = httpx.AsyncClient(timeout=30)
        self._op_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()
        await self._api.aclose()

    def reset_keypair(self) -> None:
        """Drop the cached signing keypair (called on wallet switch)."""
        self._keypair = None
        self._keypair_for = None

    def _load_keypair(self) -> Keypair:
        # Prefer the active managed wallet; fall back to wallet.json.
        if self._wallet_store is not None:
            name = self._wallet_store.active_name()
            if name is not None:
                if self._keypair_for == name and self._keypair is not None:
                    return self._keypair
                kp = self._wallet_store.keypair_of(name)
                self._keypair = kp
                self._keypair_for = name
                return kp
        if self._keypair is None:
            path = Path(self.settings.keypair_path)
            if not path.exists():
                raise ZapOutError("wallet.json keypair not found for live execution")
            raw = json.loads(path.read_text())
            self._keypair = Keypair.from_bytes(bytes(raw))
        return self._keypair

    def _owner(self) -> Pubkey:
        try:
            return self._load_keypair().pubkey()
        except ZapOutError:
            return Pubkey.from_string(self.settings.wallet_address)

    async def _token_program(self, client, mint: Pubkey) -> Pubkey:
        resp = await client.get_account_info(mint, "confirmed")
        value = resp.value
        if value is not None and value.owner == TOKEN_2022_PROGRAM_ID:
            return TOKEN_2022_PROGRAM_ID
        return TOKEN_PROGRAM_ID

    async def _pool_meta(self, pool_address: str) -> dict:
        resp = await self._http.get(
            f"{self.settings.data_api_base}/pools/{pool_address}"
        )
        resp.raise_for_status()
        return resp.json()

    async def _pool_volatility_pct(self, pool_address: str) -> float | None:
        """Percent swing (max high/min low) over last ~15 min. None if undertermined."""
        try:
            import time

            now = int(time.time())
            resp = await self._http.get(
                f"{self.settings.data_api_base}/pools/{pool_address}/ohlcv",
                params={
                    "timeframe": "5m",
                    "start_time": now - 15 * 60,
                    "end_time": now,
                },
            )
            resp.raise_for_status()
            candles = (resp.json().get("data") or [])
            if len(candles) < 2:
                return None
            hi = max(float(c.get("high") or 0) for c in candles)
            lo = min(float(c.get("low") or 0) for c in candles)
            if lo <= 0:
                return None
            return (hi - lo) / lo * 100.0
        except Exception as exc:  # noqa: BLE001
            logger.warning("volatility fetch failed for %s: %s", pool_address, exc)
            return None

    def _tokens_from_meta(self, meta: dict) -> "tuple[str, str, str, str]":
        tx = meta.get("token_x") or {}
        ty = meta.get("token_y") or {}
        token_x_mint = meta.get("tokenXMint") or tx.get("address") or ""
        token_y_mint = meta.get("tokenYMint") or ty.get("address") or ""
        token_x_sym = meta.get("tokenX") or tx.get("symbol") or ""
        token_y_sym = meta.get("tokenY") or ty.get("symbol") or ""
        return token_x_mint, token_y_mint, token_x_sym, token_y_sym

    async def plan_zap_out(self, pos: Position) -> ZapOutPlan:
        plan = ZapOutPlan(position=pos, dry_run=self.settings.auto_zap_dry_run)
        try:
            meta = await self._pool_meta(pos.pool_address)
        except httpx.HTTPError as exc:
            plan.error = f"pool meta failed: {exc}"
            return plan
        token_x_mint, token_y_mint, token_x_sym, token_y_sym = self._tokens_from_meta(meta)
        if not token_x_mint or not token_y_mint:
            plan.error = "cannot resolve pool token mints"
            return plan

        target_mint = self.settings.zap_out_target_mint or token_y_mint
        if target_mint == SOL_MINT:
            label_out = "SOL"
        elif target_mint == token_y_mint:
            label_out = token_name(token_y_sym or "")
        elif target_mint == token_x_mint:
            label_out = token_name(token_x_sym or "")
        else:
            label_out = token_name(target_mint)
        label_in = token_name(token_x_sym or "")
        short_pool = token_name(pos.pool_address)
        short_pos = token_name(pos.position_address)
        plan.steps.append(
            f"withdraw 100% of position {short_pos} from pool {short_pool}"
        )
        plan.steps.append(
            f"swap all remaining {label_in} -> {label_out} via Jupiter to exit single-token"
        )
        return plan

    async def zap_out(self, pos: Position, on_progress=None) -> ZapOutPlan:
        plan = await self.plan_zap_out(pos)
        if not plan.ok:
            return plan
        if self.settings.auto_zap_dry_run:
            plan.steps.append("AUTO ZAP OUT dry-run: no transaction was built or sent")
            return plan

        keypair = self._load_keypair()
        owner = keypair.pubkey()

        try:
            from solana.rpc.async_api import AsyncClient

            async with self._op_lock:
                async with AsyncClient(self.settings.solana_rpc_url) as client:
                    await self._execute(client, keypair, owner, pos, on_progress=on_progress)
            if plan.ok:
                plan.facts = await self._zap_facts(pos, owner)
        except SwapSkipped as exc:
            plan.steps.append(str(exc))
        except Exception as exc:
            logger.exception("zap out failed")
            plan.error = str(exc)
        return plan

    async def _zap_facts(self, pos: Position, owner: Pubkey) -> dict:
        facts = {
            "pnl_pct": pos.pnl_pct,
            "token_swapped": None,
            "token_left": None,
            "sol_balance": None,
        }
        try:
            from solana.rpc.async_api import AsyncClient

            meta = await self._pool_meta(pos.pool_address)
            tx = meta.get("token_x") or {}
            mint = Pubkey.from_string(tx.get("address", ""))
            tol = tx.get("decimals", 0)
            async with AsyncClient(self.settings.solana_rpc_url) as client:
                prog = await self._token_program(client, mint)
                ata = associated_token_address(owner, mint, prog)
                left_raw = await self._account_balance(client, ata)
                sol = (await client.get_balance(owner, "confirmed")).value / 1e9
            left = left_raw / (10 ** int(tol)) if tol else left_raw
            facts["token_left"] = left
            facts["token_swapped"] = left <= 1e-6
            facts["sol_balance"] = sol
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not gather zap facts: %s", exc)
        return facts

    async def _emit_progress(self, on_progress, pct: int, label: str) -> None:
        if on_progress is None:
            return
        try:
            await on_progress(pct, label)
        except Exception as exc:
            logger.warning("progress emit failed: %s", exc)

    def strategy_weights(
        self, strategy: str, active_id: int, min_bin: int, max_bin: int
    ) -> list[tuple[int, int]]:
        weights: list[tuple[int, int]] = []
        strategy = (strategy or "spot").lower()
        if strategy == "curve":
            for b in range(min_bin, max_bin + 1):
                dist = abs(b - active_id)
                w = max(200, 2000 - dist * 200)
                weights.append((b, w))
        elif strategy == "bidask":
            for b in range(min_bin, max_bin + 1):
                weights.append((b, 2000 if b <= active_id else 200))
        else:  # spot
            for b in range(min_bin, max_bin + 1):
                weights.append((b, 1000))
        total = sum(w for _, w in weights)
        scaled: list[tuple[int, int]] = []
        acc = 0
        for i, (b, w) in enumerate(weights):
            v = int(w / total * 10000)
            acc += v
            scaled.append((b, v))
        diff = 10000 - acc
        if scaled and diff:
            b, v = scaled[-1]
            scaled[-1] = (b, v + diff)
        return scaled

    def bin_id_from_price(self, price: float, bin_step: int) -> int:
        import math

        if price <= 0 or bin_step <= 0:
            return 0
        base = 1 + bin_step / 10000.0
        return int(round(math.log(price) / math.log(base)))

    async def open_position(
        self,
        pool_address: str,
        amount_sol: float,
        strategy: str,
        bins: int,
        on_progress=None,
        force_new: bool = False,
    ) -> dict:
        result: dict = {"ok": False, "error": None, "position": None, "range": None}
        try:
            from solana.rpc.async_api import AsyncClient

            if amount_sol <= 0:
                raise ZapOutError("amount must be > 0")
            # A single position account spans at most ~70 bins. Cap the range so
            # one open always creates exactly ONE position in the pool (never
            # multiple positions that look like duplicate opens).
            bins = min(70, max(2, int(bins)))
            keypair = self._load_keypair()
            owner = keypair.pubkey()

            pool_meta = await self._pool_meta(pool_address)
            tx_m, ty_m = pool_meta.get("token_x") or {}, pool_meta.get("token_y") or {}
            tx_mint_s, ty_mint_s = tx_m.get("address", ""), ty_m.get("address", "")
            if ty_mint_s != SOL_MINT:
                raise ZapOutError("SOL-side open only supported when token Y is SOL")

            # HARD GUARD: never create a duplicate position. If the wallet already
            # holds a funded position in this exact pool, refuse to open a fresh
            # one and instead "reuse" the existing — whatever the caller (autofarm,
            # queued reopen, or manual) requested.
            #
            # EXCEPTION: a rebalanced reopen passes force_new=True — a rebalance
            # exists to centre a FRESH position at the current price, and reusing a
            # contingent funded position defeats that (the old range stays sticky).
            if not force_new:
                existing_addr = await self._existing_pool_position(pool_address)
                if existing_addr is not None:
                    logger.info(
                        "open_position guard: position already exists in pool; not opening duplicate (%s)",
                        existing_addr,
                    )
                    await self._emit_progress(on_progress, 100, "Position already open — reusing")
                    return {
                        "ok": True,
                        "position": existing_addr,
                        "positions": [existing_addr],
                        "reused": True,
                    }

            async with self._op_lock:
                async with AsyncClient(self.settings.solana_rpc_url) as client:
                    await self._open_position_locked(
                        client, keypair, owner, pool_address, pool_meta,
                        amount_sol, strategy, bins, result, on_progress,
                    )
                    return result
        except Exception as exc:
            logger.exception("open_position failed")
            result["error"] = str(exc)
            try:
                from solana.rpc.async_api import AsyncClient as _CleanupClient

                async with _CleanupClient(self.settings.solana_rpc_url) as client:
                    await self._unwrap_sol(client, keypair, owner)
            except Exception:
                pass
        return result

    async def _open_position_locked(
        self,
        client,
        keypair,
        owner,
        pool_address: str,
        pool_meta: dict,
        amount_sol: float,
        strategy: str,
        bins: int,
        result: dict,
        on_progress,
    ) -> None:
        from solders import system_program
        from solders.keypair import Keypair as _Kp
        from solders.system_program import TransferParams
        from .dlmm_ix import (
            BID_ASK_ONE_SIDE,
            CURVE_ONE_SIDE,
            SPOT_ONE_SIDE,
            bin_id_to_bin_array_index,
            bin_array_pda,
            build_add_liquidity_by_strategy_one_side,
            build_initialize_position2,
            build_sync_native,
        )

        tx_m, ty_m = pool_meta.get("token_x") or {}, pool_meta.get("token_y") or {}
        tx_mint_s, ty_mint_s = tx_m.get("address", ""), ty_m.get("address", "")
        tx_mint = Pubkey.from_string(tx_mint_s)
        ty_mint = Pubkey.from_string(ty_mint_s)
        lb_pair = Pubkey.from_string(pool_address)
        px = await self._token_program(client, tx_mint)
        py = await self._token_program(client, ty_mint)
        ata_x = associated_token_address(owner, tx_mint, px)
        ata_y = associated_token_address(owner, ty_mint, py)
        reserve_x = reserve_pda(tx_mint, lb_pair)
        reserve_y = reserve_pda(ty_mint, lb_pair)
        active_id = await self._pool_active_bin(client, lb_pair)

        try:
            await self._unwrap_sol(client, keypair, owner)
        except Exception:
            pass

        await self._emit_progress(on_progress, 15, "Preparing SOL…")
        if not await self._account_exists(client, ata_y):
            await self._send_ata(client, keypair, owner, ty_mint, py)
        if not await self._account_exists(client, ata_x):
            await self._send_ata(client, keypair, owner, tx_mint, px)
        amount_lamports = int(amount_sol * 1e9)
        sol_bal = (await client.get_balance(owner, "confirmed")).value
        if sol_bal < amount_lamports + 1_000_000:
            raise ZapOutError("not enough native SOL balance")
        wrap_tx = Transaction.new_with_payer(
            [
                system_program.transfer(
                    TransferParams(
                        from_pubkey=owner,
                        to_pubkey=ata_y,
                        lamports=amount_lamports,
                    )
                ),
                build_sync_native(ata_y),
            ],
            owner,
        )
        bh = (await client.get_latest_blockhash("confirmed")).value.blockhash
        wrap_tx.sign([keypair], bh)
        sim = await client.simulate_transaction(wrap_tx, commitment="confirmed")
        if sim.value.err:
            raise ZapOutError(f"wrap simulation failed: {sim.value.err}")
        sig = (
            await client.send_raw_transaction(
                bytes(wrap_tx), opts=TxOpts(skip_preflight=True)
            )
        ).value
        await self._wait_confirmation(client, sig)

        await self._emit_progress(on_progress, 35, "Choosing range…")

        strategy_type = {
            "curve": CURVE_ONE_SIDE,
            "bidask": BID_ASK_ONE_SIDE,
        }.get((strategy or "spot").lower(), SPOT_ONE_SIDE)

        # The one-side strategy reverts with ZeroLiquidity (3007) when the active
        # bin drops below the deposit's min bin. The range is a bid-side range whose
        # top is pinned to the active bin, so a fast price drop between our fetch
        # and the sim/send leaves it unfillable. On each retry we refresh the active
        # bin AND widen the range downward so a moving active bin stays inside the
        # fillable bid-side range, and we raise max_active_bin_slippage so the
        # program doesn't reject the deposit on slippage before it can fill. A drop
        # beyond the slippage window surfaces as ExceededBinSlippage (3004) which we
        # also treat as retryable.
        #
        # SAFETY NET: once any chunk CONFIRMS on-chain, we never retry or report
        # a plain failure — any later chunk error only logs and we return success
        # with the confirmed positions. This guarantees we can't leave a "confirmed
        # but reported failed" position that a caller would duplicate.
        # Robustness model for one open:
        #  - 3007/6007 ZeroLiquidity: the bid-side range stopped spanning the
        #    active bin (active dropped below min_bin_id). Widen the range
        #    downward (bounded) and re-fetch the active bin each retry.
        #  - 3004/6004 ExceededBinSlippage: active moved beyond the window; also
        #    retryable.
        #  - "did not confirm in time": the tx was released but finality is
        #    ambiguous (stale blockhash / slow RPC). This is retryable ONLY if no
        #    chunk confirmed on-chain — the on-chain funding check below prevents
        #    double-opening a landed-but-unpolled position.
        # SAFETY NET: once any chunk CONFIRMS on-chain, we keep it and stop — never
        # retry or report a plain failure (prevents duplicate positions).
        max_open_retries = 8
        max_bin_slippage = 500
        last_open_err: Exception | None = None
        positions: list[str] = []
        for attempt in range(max_open_retries):
            opened_here: list[str] = []
            # A single DLMM position spans at most ~70 bins. NEVER widen the
            # retry beyond 70, otherwise a single open would split into multiple
            # positions (the LPC duplicate regression). On retry we still refresh
            # the active bin (the real fix for ZeroLiquidity), but keep the range
            # within one position. Initial range uses the requested `bins` (which
            # is already capped at 70 by open_position); retries keep the same
            # width so we never create a 2nd position.
            retry_bins = min(70, max(2, int(bins)))
            try:
                active_id = await self._pool_active_bin(client, lb_pair)
                upper = active_id
                lower = active_id - (retry_bins - 1)
                total_bin_ids = list(range(lower, upper + 1))
                chunks = [
                    total_bin_ids[i : i + 70]
                    for i in range(0, len(total_bin_ids), 70)
                ]
                bitmap_ext = await self._bitmap_addr(client, lb_pair)
                n_chunks = len(chunks)

                for ci, chunk in enumerate(chunks):
                    cl, cu = chunk[0], chunk[-1]
                    chunk_amount = int(
                        amount_lamports * len(chunk) / len(total_bin_ids)
                    )
                    if chunk_amount <= 0:
                        raise ZapOutError("open deposit amount is too small (sub-lamport per bin)")
                    new_pos = _Kp()
                    arr_lo = bin_array_pda(lb_pair, bin_id_to_bin_array_index(cl))
                    arr_hi = bin_array_pda(lb_pair, bin_id_to_bin_array_index(cu))
                    if arr_lo == arr_hi:
                        for alt in (
                            bin_id_to_bin_array_index(cu) + 1,
                            bin_id_to_bin_array_index(cu) - 1,
                        ):
                            cand = bin_array_pda(lb_pair, alt)
                            if await self._account_exists(client, cand):
                                arr_hi = cand
                                break
                    init_ix = build_initialize_position2(
                        payer=owner,
                        position=new_pos.pubkey(),
                        lb_pair=lb_pair,
                        owner=owner,
                        lower_bin_id=cl,
                        width=len(chunk),
                    )
                    add_ix = build_add_liquidity_by_strategy_one_side(
                        position=new_pos.pubkey(),
                        lb_pair=lb_pair,
                        bin_array_lower=arr_lo,
                        bin_array_upper=arr_hi,
                        bin_array_bitmap_extension=bitmap_ext,
                        user_token=ata_y,
                        reserve=reserve_y,
                        token_mint=ty_mint,
                        sender=owner,
                        token_program=py,
                        amount=chunk_amount,
                        active_id=active_id,
                        max_active_bin_slippage=max_bin_slippage,
                        min_bin_id=cl,
                        max_bin_id=cu,
                        strategy_type=strategy_type,
                    )
                    ix_list = [_compute_limit_ix(), init_ix, add_ix]
                    # Simulate with a valid blockhash.
                    bh = (await client.get_latest_blockhash("confirmed")).value.blockhash
                    tx = Transaction.new_with_payer(ix_list, owner)
                    tx.sign([keypair, new_pos], bh)
                    sim = await client.simulate_transaction(tx, commitment="confirmed")
                    if sim.value.err:
                        raise ZapOutError(
                            f"open simulation failed (position {ci + 1}/{n_chunks}): {sim.value.err}"
                        )
                    # Re-sign with a FRESH blockhash immediately before sending so
                    # the released tx can't be silently dropped on an expired block.
                    # Use the same "confirmed" commitment the rest of the flow uses
                    # ("final" is rejected by this solana-py version as a string).
                    bh2 = (await client.get_latest_blockhash("confirmed")).value.blockhash
                    tx2 = Transaction.new_with_payer(ix_list, owner)
                    tx2.sign([keypair, new_pos], bh2)
                    try:
                        sig = (
                            await client.send_raw_transaction(
                                bytes(tx2), opts=TxOpts(skip_preflight=True)
                            )
                        ).value
                        await self._wait_confirmation(client, sig)
                    except Exception as exc:  # noqa: BLE001
                        # Post-send ambiguity: the tx may have landed. Verify
                        # on-chain; if it exists, count it as confirmed.
                        if not await self._position_is_funded(str(new_pos.pubkey())):
                            raise
                        logger.warning(
                            "open chunk %d/%d confirmed on-chain despite poll issue: %s",
                            ci + 1, n_chunks, exc,
                        )
                    opened_here.append(str(new_pos.pubkey()))
                    await self._emit_progress(
                        on_progress,
                        45 + int(50 * (ci + 1) / n_chunks),
                        f"Opening position {ci + 1}/{n_chunks}…",
                    )
            except ZapOutError as exc:
                if opened_here:
                    # At least one chunk confirmed — keep them and stop. A later
                    # chunk error must NOT cause a retry (would duplicate).
                    last_open_err = exc
                    logger.warning(
                        "open stopped after %d chunk(s) confirmed: %s", len(opened_here), exc
                    )
                    positions = opened_here
                    break
                last_open_err = exc
                if not _is_retryable_open(exc):
                    raise
                logger.warning(
                    "open deposit transient (attempt %d/%d); retrying with %d-bin span: %s",
                    attempt + 1, max_open_retries, retry_bins, exc,
                )
                if attempt < max_open_retries - 1:
                    await asyncio.sleep(1 + attempt)
                continue
            except Exception as exc:  # noqa: BLE001
                # Generic exception. If anything confirmed, keep it (safety net).
                last_open_err = exc
                if opened_here:
                    logger.warning(
                        "open stopped after %d chunk(s) confirmed (generic): %s",
                        len(opened_here), exc,
                    )
                    positions = opened_here
                    break
                raise

            positions = opened_here
            break

        if not positions:
            raise last_open_err if last_open_err else ZapOutError("open deposit failed")

        try:
            await self._verify_opened_funding(client, positions)
        except ZapOutError:
            # The verification uses on-chain bin shares now, but guard against the
            # rare case where a funded position still can't be decoded (older
            # position layouts). If the created account holds SOL/rent it likely
            # has liquidity; refusing to raise when we cannot positively confirm
            # emptiness means we arm it rather than leave an unprotected position.
            funded_any = False
            from solders.pubkey import Pubkey as _PK
            from .dlmm_ix import decode_position_v2

            for addr in positions:
                try:
                    info = (await client.get_account_info(_PK.from_string(addr), "confirmed")).value
                    if info is None:
                        continue
                    dec = decode_position_v2(bytes(info.data))
                    if dec is not None and sum(dec[2]) > 0:
                        funded_any = True
                        break
                except Exception:
                    continue
            if funded_any:
                logger.info(
                    "funding verify flagged empty but account holds bin shares; treating open as funded"
                )
                await self._emit_progress(on_progress, 100, "Done")
                result["ok"] = True
                result["position"] = positions[0]
                result["positions"] = positions
                result["range"] = (lower, upper)
                try:
                    await self._unwrap_sol(client, keypair, owner)
                except Exception:
                    logger.exception("unwrap leftover WSOL after open failed")
                return
            for addr in positions:
                try:
                    await self._close_empty_position(client, keypair, owner, addr)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("cleanup close of empty position %s failed: %s", addr, exc)
            raise

        await self._emit_progress(on_progress, 100, "Done")
        result["ok"] = True
        result["position"] = positions[0]
        result["positions"] = positions
        result["range"] = (lower, upper)
        try:
            await self._unwrap_sol(client, keypair, owner)
        except Exception:
            logger.exception("unwrap leftover WSOL after open failed")

    async def _verify_opened_funding(
        self,
        client,
        positions: list[str],
        tries: int = 8,
        interval: float = 0.4,
    ) -> None:
        """Ensure the freshly opened position(s) actually hold funded liquidity.

        The position account is initialised and funded in the SAME transaction, so
        on-chain bin shares are the authoritative check (no indexer lag, unlike
        the data API which produced false "~$0" readings). We decode each new
        position account; if total bin shares > 0 it is funded.

        Only a position that DECODES with zero shares is treated as empty. A
        transient read error/absent account never fails the open (the deposit had
        already confirmed); we keep polling and, if unresolved at the end, accept
        it as funded rather than risk closing an actually-funded position.
        """
        from solders.pubkey import Pubkey
        from .dlmm_ix import decode_position_v2

        empty: list[str] = []
        unresolved = set(positions)
        for attempt in range(tries):
            still: list[str] = []
            for addr in unresolved:
                try:
                    info = (await client.get_account_info(Pubkey.from_string(addr), "confirmed")).value
                    if info is None:
                        still.append(addr)
                        continue
                    decoded = decode_position_v2(bytes(info.data))
                    if decoded is None or sum(decoded[2]) <= 0:
                        empty.append(addr)
                    # else: shares > 0 -> funded, drop from unresolved
                except Exception as exc:  # noqa: BLE001
                    logger.debug("funding verify unresolved for %s: %s", addr, exc)
                    still.append(addr)
            unresolved = {a for a in still if a not in empty}
            if not unresolved:
                break
            await asyncio.sleep(interval)

        if empty:
            logger.warning("position(s) decoded with zero bin shares: %s", empty)
            raise ZapOutError(
                "position opened but holds zero bin liquidity after confirmation; will close & retry"
            )
        if unresolved:
            # The position account could not be confirmed present on-chain after
            # repeated retries. This means the open likely did NOT land (tx
            # reverted / expired / RPC blip), so it is NOT safe to report success.
            # Raise so the caller treats it as a failed open (retries/queues the
            # reopen) rather than booking a position that doesn't exist.
            logger.warning(
                "could not confirm position account(s) on-chain after retries: %s", list(unresolved)
            )
            raise ZapOutError(
                "position could not be confirmed on-chain after opening; treating as failed open"
            )

    async def _close_empty_position(
        self, client, keypair: Keypair, owner: Pubkey, position_address: str
    ) -> None:
        # Best-effort close. DLMM reverts with NonEmptyPosition (6030) if the
        # position somehow still holds liquidity, so this is safe: a truly empty
        # ("0-position") account gets closed, a funded one is left untouched.
        try:
            ix = build_close_position2(
                position=Pubkey.from_string(position_address),
                sender=owner,
                rent_receiver=owner,
            )
            await self._send_ix(client, keypair, owner, [ix], label="close_empty_position")
        except Exception as exc:
            logger.warning("close_empty_position failed (leaving as-is): %s", exc)

    async def rebalance(self, pos, strategy="spot", bins=50, amount_sol: float | None = None) -> dict:
        meta = await self._pool_meta(pos.pool_address)
        ty = meta.get("token_y") or {}
        sol_price = float(ty.get("price") or 0)
        if amount_sol is None or amount_sol <= 0:
            # Recompute from the position's current value only as a fallback.
            total_usd = pos.unrealized.balance_token_x.usd_float + pos.unrealized.balance_token_y.usd_float
            if sol_price > 0:
                amount_sol = total_usd / sol_price
            else:
                # never treat a USD figure as SOL (would over-encumber the wallet)
                amount_sol = pos.liquidity_usd / 150.0 if pos.liquidity_usd > 0 else 0.0
        if not self.settings.rebalance_reopen:
            # SAFETY NET: a rebalance is close-AND-reopen. If reopening is
            # disabled, closing first would strand the capital in SOL with no
            # position (and the monitor would nag forever). Refuse to close so
            # the position keeps its liquidity; the caller reports it clearly.
            logger.info(
                "rebalance skipped: REBALANCE_REOPEN is disabled; keeping position %s",
                pos.position_address,
            )
            return {
                "ok": False,
                "error": "reopen disabled; rebalance skipped — position kept",
                "skipped": True,
            }
        plan = await self.zap_out(pos)
        if not plan.ok:
            raise ZapOutError(f"close failed: {plan.error}")
        import asyncio

        # Dead-coin guard: after closing to SOL, do NOT re-enter the same pool if
        # the token has become low-volatility (dead/slow). Keeps capital in SOL
        # instead of redeploying into a position that stalls out-of-range.
        if self.settings.reopen_skip_dead_coin:
            vol = await self._pool_volatility_pct(pos.pool_address)
            if vol is not None and vol < self.settings.oor_exit_vol_max:
                logger.info(
                    "rebalance: skipping reopen of %s (dead coin, vol %.2f%% < %.2f%%)",
                    pos.pool_address, vol, self.settings.oor_exit_vol_max,
                )
                return {"ok": False, "error": "dead coin; not reopening", "closed": True,
                        "skip_reopen": True, "amount_sol": amount_sol}

        last_err: str = "unknown"
        for attempt in range(4):
            try:
                # Force a FRESH open at the current price. The old position was
                # already closed by zap_out; do NOT reuse a contingent funded
                # position in the pool (that would leave a sticky old-range
                # position "rebalanced" in name only).
                res = await self.open_position(
                    pool_address=pos.pool_address,
                    amount_sol=amount_sol,
                    strategy=strategy,
                    bins=bins,
                    force_new=True,
                )
                if res.get("ok"):
                    return res
                last_err = res.get("error") or "open failed"
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
            if attempt < 3:
                logger.warning(
                    "reopen attempt %d/4 failed (retrying): %s", attempt + 1, last_err
                )
                await asyncio.sleep(2 * (attempt + 1))
        # All reopen attempts failed after the close already landed. Report this
        # so the caller queues the reopen for a later retry (never silently drop
        # the position). amount_sol is included so the queued reopen knows how
        # much SOL to redeploy.
        logger.warning("reopen fully failed after close: %s", last_err)
        return {"ok": False, "error": f"reopen failed: {last_err}", "closed": True, "amount_sol": amount_sol}

    async def _existing_pool_position(self, pool_address: str) -> str | None:
        """Return the address of an already-open, FUNDED position in this pool, if any.

        Uses the data API to find candidates but then verifies on-chain that the
        position account still holds real bin liquidity. This guards against a
        just-closed position/account lingering in the API (stale indexer) being
        wrongly "reused" — which would otherwise report a successful reopen on a
        position that no longer exists.
        """
        try:
            open_pos = await self._api.open_positions_for_pool(
                pool_address, str(self._owner())
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("existing-pool-position check failed: %s", exc)
            return None
        for p in open_pos:
            if p.is_closed or p.liquidity_usd <= 0:
                continue
            if await self._position_is_funded(p.position_address):
                return p.position_address
        return None

    async def _position_shares_empty(self, client, position: Pubkey) -> bool:
        """True if the on-chain position account exists but holds ZERO bin shares.

        Used to detect a remove_liquidity that actually landed (shares -> 0) but
        whose confirmation poll timed out, so we can continue to claim/close.
        """
        try:
            from .dlmm_ix import decode_position_v2

            info = (await client.get_account_info(position, "confirmed")).value
            if info is None:
                return True  # account gone entirely
            decoded = decode_position_v2(bytes(info.data))
            if decoded is None:
                return False
            return sum(decoded[2]) <= 0
        except Exception as exc:  # noqa: BLE001
            logger.warning("shares-empty check failed for %s: %s", position, exc)
            return False

    async def _position_is_funded(self, position_address: str) -> bool:
        """True if the position account exists on-chain holding bin shares > 0."""
        try:
            from solana.rpc.async_api import AsyncClient
            from .dlmm_ix import decode_position_v2

            async with AsyncClient(self.settings.solana_rpc_url) as client:
                for _ in range(3):  # brief retry for propagation
                    info = (
                        await client.get_account_info(
                            Pubkey.from_string(position_address), "confirmed"
                        )
                    ).value
                    if info is None:
                        return False
                    decoded = decode_position_v2(bytes(info.data))
                    if decoded is not None and sum(decoded[2]) > 0:
                        return True
                    return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("funded check failed for %s: %s", position_address, exc)
            return False
        return False

    def _mirror_distribution(
        self,
        shares_profile: list[float] | None,
        active_id: int,
        half_bins: int,
    ) -> list[tuple[int, int, int]]:
        if not shares_profile:
            return []
        width = half_bins * 2 + 1
        new_min = active_id - half_bins
        populated: list[tuple[int, float]] = [
            (new_min + i, shares_profile[i])
            for i in range(min(width, len(shares_profile)))
            if shares_profile[i] > 0
        ]
        total = sum(w for _, w in populated)
        if total <= 0:
            return []
        pcts = [round(w / total * 10000) for _, w in populated]
        remainder = 10000 - sum(pcts)
        if pcts:
            pcts[0] += remainder
        return [
            (bin_id, pct, pct)
            for (bin_id, _), pct in zip(populated, pcts)
        ]

    async def _capture_shares(self, position_address: str) -> list[float] | None:
        from .dlmm_ix import decode_position_v2

        try:
            from solana.rpc.async_api import AsyncClient

            async with AsyncClient(self.settings.solana_rpc_url) as client:
                resp = await client.get_account_info(
                    Pubkey.from_string(position_address), "confirmed"
                )
                if resp.value is None:
                    return None
                decoded = decode_position_v2(bytes(resp.value.data))
                if decoded is None:
                    return None
                _lower, _upper, shares = decoded
                from .dlmm_ix import share_weights

                weights = share_weights(shares)
                if not weights:
                    return None
                return weights
        except Exception as exc:
            logger.warning("could not capture position shares: %s", exc)
            return None

    async def _execute(self, client, keypair: Keypair, owner: Pubkey, pos: Position, on_progress=None) -> None:
        meta = await self._pool_meta(pos.pool_address)
        token_x_mint_s, token_y_mint_s, _, _ = self._tokens_from_meta(meta)
        token_x_mint = Pubkey.from_string(token_x_mint_s)
        token_y_mint = Pubkey.from_string(token_y_mint_s)
        lb_pair = Pubkey.from_string(pos.pool_address)
        position = Pubkey.from_string(pos.position_address)

        token_x_program, token_y_program = await asyncio.gather(
            self._token_program(client, token_x_mint),
            self._token_program(client, token_y_mint),
        )

        ata_x = associated_token_address(owner, token_x_mint, token_x_program)
        ata_y = associated_token_address(owner, token_y_mint, token_y_program)

        reserve_x = reserve_pda(token_x_mint, lb_pair)
        reserve_y = reserve_pda(token_y_mint, lb_pair)

        bin_arrays_meta = bin_arrays_for_range(
            lb_pair, pos.lower_bin_id, pos.upper_bin_id
        )
        bitmap_ext = await self._bitmap_addr(client, lb_pair)

        await self._emit_progress(on_progress, 8, "Starting zap-out…")
        for ata, mat, program in (
            (ata_x, token_x_mint, token_x_program),
            (ata_y, token_y_mint, token_y_program),
        ):
            if not await self._account_exists(client, ata):
                await self._send_ata(client, keypair, owner, mat, program)
        await self._emit_progress(on_progress, 18, "Checking token accounts…")

        if pos.upper_bin_id < pos.lower_bin_id:
            raise ZapOutError("invalid position bin range")

        bc_ix_chunks = bin_range_chunks(pos.lower_bin_id, pos.upper_bin_id)
        removed = False
        combined = build_remove_liquidity_by_range2(
            position=position,
            lb_pair=lb_pair,
            bin_arrays=bin_arrays_meta,
            token_x_mint=token_x_mint,
            token_y_mint=token_y_mint,
            user_token_x=ata_x,
            user_token_y=ata_y,
            reserve_x=reserve_x,
            reserve_y=reserve_y,
            sender=owner,
            token_x_program=token_x_program,
            token_y_program=token_y_program,
            from_bin_id=pos.lower_bin_id,
            to_bin_id=pos.upper_bin_id,
            bps_to_remove=BPS_POSITION_TO_REMOVE,
            bin_array_bitmap_extension=bitmap_ext,
        )
        try:
            await self._emit_progress(on_progress, 25, "Removing liquidity…")
            await self._send_ix(client, keypair, owner, [combined], label="remove_liquidity")
            removed = True
        except ZapOutError as exc:
            if "3007" in str(exc) or "ZeroLiquidity" in str(exc):
                logger.info("remove_liquidity: position already empty; skipping removal (%s)", exc)
                removed = True
            elif "remove_liquidity simulation failed" in str(exc):
                logger.info("combined remove failed; falling back to chunked: %s", exc)
            elif await self._position_shares_empty(client, position):
                # The remove tx likely LANDED on-chain but the confirmation poll
                # timed out (RPC blip). Liquidity is gone -> proceed to claim/close
                # so we don't leave a drained shell with stale fees open.
                logger.info(
                    "remove_liquidity reported failure but position now empty on-chain; continuing to close"
                )
                removed = True
            else:
                raise

        if not removed:
            total = max(len(bc_ix_chunks), 1)
            done = 0
            for from_bin_id, to_bin_id in bc_ix_chunks:
                arr = bin_array_pda(lb_pair, bin_id_to_bin_array_index(from_bin_id))
                if not await self._account_exists(client, arr):
                    continue
                done += 1
                await self._emit_progress(
                    on_progress,
                    18 + int(40 * done / total),
                    f"Removing liquidity… {done}/{total}",
                )
                ix = build_remove_liquidity_by_range2(
                position=position,
                lb_pair=lb_pair,
                bin_arrays=bin_arrays_meta,
                token_x_mint=token_x_mint,
                token_y_mint=token_y_mint,
                user_token_x=ata_x,
                user_token_y=ata_y,
                reserve_x=reserve_x,
                reserve_y=reserve_y,
                sender=owner,
                token_x_program=token_x_program,
                token_y_program=token_y_program,
                from_bin_id=from_bin_id,
                to_bin_id=to_bin_id,
                bps_to_remove=BPS_POSITION_TO_REMOVE,
                bin_array_bitmap_extension=bitmap_ext,
            )
                try:
                    await self._send_ix(client, keypair, owner, [ix], label="remove_liquidity")
                except ZapOutError as exc:
                    if "3007" in str(exc) or "ZeroLiquidity" in str(exc):
                        logger.info("chunk %s..%s already empty; skipping (%s)", from_bin_id, to_bin_id, exc)
                        continue
                    if await self._position_shares_empty(client, position):
                        logger.info(
                            "chunk remove reported failure but position empty; continuing to close"
                        )
                        removed = True
                        break
                    raise

        await self._emit_progress(on_progress, 62, "Claiming fees & closing position…")

        final_ixs = [
            build_claim_fee2(
                lb_pair=lb_pair,
                position=position,
                sender=owner,
                reserve_x=reserve_x,
                reserve_y=reserve_y,
                user_token_x=ata_x,
                user_token_y=ata_y,
                token_x_mint=token_x_mint,
                token_y_mint=token_y_mint,
                token_x_program=token_x_program,
                token_y_program=token_y_program,
                lower_bin_id=pos.lower_bin_id,
                upper_bin_id=pos.upper_bin_id,
                bin_arrays=bin_arrays_meta,
            ),
            build_close_position2(position=position, sender=owner, rent_receiver=owner),
        ]
        try:
            await self._send_ix(client, keypair, owner, final_ixs, label="claim/close")
        except ZapOutError as exc:
            if "3007" in str(exc) or "ZeroLiquidity" in str(exc):
                # SAFETY NET: claim_fee reverts ZeroLiquidity when the position
                # is already drained (e.g. remove landed in a prior attempt but
                # the confirmation poll timed out). The liquidity is already out;
                # treat this as recoverable, not a failed zap-out. Close the
                # empty shell alone to recover rent, then continue to swap.
                if await self._position_shares_empty(client, position):
                    logger.info(
                        "claim/close ZeroLiquidity but position drained; closing alone to recover rent (%s)",
                        exc,
                    )
                    try:
                        await self._send_ix(
                            client,
                            keypair,
                            owner,
                            [
                                build_close_position2(
                                    position=position,
                                    sender=owner,
                                    rent_receiver=owner,
                                )
                            ],
                            label="close_position",
                        )
                    except Exception as close_exc:  # noqa: BLE001
                        logger.warning("close_position alone failed: %s", close_exc)
                else:
                    raise
            else:
                raise

        await self._emit_progress(on_progress, 76, "Swapping to SOL…")

        try:
            await self._swap_to_target(client, keypair, owner, token_x_mint, token_y_mint, ata_x)
        except SwapSkipped:
            raise
        except Exception as exc:
            logger.warning("swap to target failed: %s", exc)
            raise SwapSkipped(f"funds withdrawn to wallet, but swap-to-SOL skipped: {exc}")

        await self._emit_progress(on_progress, 90, "Unwrapping SOL…")
        await self._unwrap_sol(client, keypair, owner)
        await self._emit_progress(on_progress, 100, "Done")

    async def _unwrap_sol(self, client, keypair: Keypair, owner: Pubkey) -> None:
        from spl.token.instructions import CloseAccountParams, close_account
        from solana.rpc.types import TokenAccountOpts

        wsol = Pubkey.from_string(SOL_MINT)
        try:
            owned = (
                await client.get_token_accounts_by_owner(
                    owner,
                    TokenAccountOpts(mint=wsol),
                    commitment="confirmed",
                )
            ).value
        except Exception as exc:
            logger.warning("could not list WSOL accounts: %s", exc)
            return
        for item in owned or []:
            addr = item.pubkey
            try:
                bal = (await client.get_token_account_balance(addr, "confirmed")).value
                amount = int(bal.amount) if bal else 0
            except Exception:
                amount = 0
            if amount <= 0:
                continue
            ix = close_account(
                CloseAccountParams(
                    program_id=TOKEN_PROGRAM_ID,
                    account=addr,
                    dest=owner,
                    owner=owner,
                    signers=[],
                )
            )
            try:
                await self._send_ix(client, keypair, owner, [ix], label="unwrap_sol")
            except Exception as exc:  # noqa: BLE001
                logger.warning("unwrap_sol failed for %s: %s", addr, exc)

    async def _send_ata(self, client, keypair: Keypair, owner: Pubkey, mint: Pubkey, program: Pubkey) -> None:
        await self._send_ix(client, keypair, owner, [build_create_ata(owner, owner, mint, program)], label="create_ata")

    async def _send_ix(self, client, keypair: Keypair, owner: Pubkey, ixs, label: str = "") -> None:
        import asyncio

        last_error = None
        last_sig = None
        for attempt in range(3):
            try:
                if last_sig is not None:
                    st = (await client.get_signature_statuses([last_sig])).value
                    if st and st[0] is not None:
                        if st[0].err:
                            raise ZapOutError(f"{label} failed: {st[0].err}")
                        return  # a prior send actually landed
                bh = (await client.get_latest_blockhash("confirmed")).value.blockhash
                full_ixs = [_compute_limit_ix()] + list(ixs)
                tx = Transaction.new_with_payer(full_ixs, owner)
                tx.sign([keypair], bh)
                if attempt == 0:
                    sim = await client.simulate_transaction(tx, commitment="confirmed")
                    if sim.value.err:
                        raise ZapOutError(f"{label} simulation failed: {sim.value.err}")
                sig = (
                    await client.send_raw_transaction(
                        bytes(tx), opts=TxOpts(skip_preflight=True)
                    )
                ).value
                last_sig = sig
                await self._wait_confirmation(client, sig)
                return
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                logger.warning("%s attempt %d/3 failed: %s", label, attempt + 1, exc)
                if attempt < 2:
                    await asyncio.sleep(1 + attempt)
        if last_sig is not None:
            try:
                st = (await client.get_signature_statuses([last_sig])).value
                if st and st[0] is not None and not st[0].err:
                    return
            except Exception:  # noqa: BLE001
                pass
        raise ZapOutError(f"{label} failed: {last_error}")

    async def _swap_to_target(
        self,
        client,
        keypair: Keypair,
        owner: Pubkey,
        token_x_mint: Pubkey,
        token_y_mint: Pubkey,
        ata_x: Pubkey,
    ) -> None:
        target = self.settings.zap_out_target_mint or str(token_y_mint)
        if target == str(token_x_mint):
            return
        output_mint = Pubkey.from_string(target)
        output_program = await self._token_program(client, output_mint)
        ata_out = associated_token_address(owner, output_mint, output_program)
        if not await self._account_exists(client, ata_out):
            ixs = [build_create_ata(owner, owner, output_mint, output_program)]
            latest = (await client.get_latest_blockhash("confirmed")).value.blockhash
            setup = Transaction.new_with_payer(ixs, owner)
            setup.sign([keypair], latest)
            (await client.send_raw_transaction(bytes(setup))).value

        input_mint = str(token_x_mint)
        import asyncio

        last_err: Exception | None = None
        for attempt in range(4):
            amount = await self._account_balance(client, ata_x)
            if amount <= 0:
                return  # token already gone -> swap already landed
            try:
                quote = await self._jupiter_quote(input_mint, target, amount)
                if quote.get("error"):
                    raise ZapOutError(
                        "jupiter quote error: {}".format(quote.get("error"))
                    )
                swap_body = {
                    "quoteResponse": quote,
                    "userPublicKey": str(owner),
                    "wrapAndUnwrapSol": True,
                    "dynamicComputeUnitLimit": True,
                    "fromTokenAccount": str(ata_x),
                    "toTokenAccount": str(ata_out),
                }
                resp = await self._http.post(
                    f"{self.settings.jupiter_quote_url}/swap", json=swap_body
                )
                resp.raise_for_status()
                swap_tx_b64 = resp.json()["swapTransaction"]
                versioned = VersionedTransaction.from_bytes(
                    base64.b64decode(swap_tx_b64)
                )
                signed = VersionedTransaction(versioned.message, [keypair])
                sig = (
                    await client.send_raw_transaction(
                        bytes(signed), opts=TxOpts(skip_preflight=True)
                    )
                ).value
                await self._wait_confirmation(client, sig)
                if await self._account_balance(client, ata_x) <= 0:
                    return
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                logger.warning(
                    "swap-to-SOL attempt %d/4 failed: %s", attempt + 1, exc
                )
                if attempt < 3:
                    await asyncio.sleep(2 * (attempt + 1))
        if await self._account_balance(client, ata_x) <= 0:
            return  # a prior attempt actually landed
        raise ZapOutError(f"swap to SOL failed after retries: {last_err}")

    async def _jup_swap(
        self,
        client,
        keypair: Keypair,
        owner: Pubkey,
        input_mint: str,
        amount_raw: int,
        output_mint: str,
    ) -> None:
        if amount_raw <= 0:
            return
        out_pubkey = Pubkey.from_string(output_mint)
        out_program = await self._token_program(client, out_pubkey)
        ata_out = associated_token_address(owner, out_pubkey, out_program)
        if not await self._account_exists(client, ata_out):
            latest = (await client.get_latest_blockhash("confirmed")).value.blockhash
            setup = Transaction.new_with_payer(
                [build_create_ata(owner, owner, out_pubkey, out_program)], owner
            )
            setup.sign([keypair], latest)
            (await client.send_raw_transaction(bytes(setup))).value
        quote = await self._jupiter_quote(input_mint, output_mint, amount_raw)
        if quote.get("error"):
            raise ZapOutError("jupiter quote error: {}".format(quote.get("error")))
        swap_body = {
            "quoteResponse": quote,
            "userPublicKey": str(owner),
            "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True,
        }
        resp = await self._http.post(
            f"{self.settings.jupiter_quote_url}/swap", json=swap_body
        )
        resp.raise_for_status()
        swap_tx_b64 = resp.json()["swapTransaction"]
        versioned = VersionedTransaction.from_bytes(base64.b64decode(swap_tx_b64))
        signed = VersionedTransaction(versioned.message, [keypair])
        sig = (
            await client.send_raw_transaction(
                bytes(signed), opts=TxOpts(skip_preflight=True)
            )
        ).value
        await self._wait_confirmation(client, sig)

    async def sniper_buy(
        self, mint: str, amount_sol: float, on_progress=None
    ) -> dict:
        """Buy `amount_sol` SOL of a token via Jupiter. Used by the creator sniper."""
        from solana.rpc.async_api import AsyncClient as _AC

        if amount_sol <= 0:
            return {"ok": False, "error": "amount must be > 0"}
        keypair = self._load_keypair()
        owner = keypair.pubkey()
        try:
            amount_raw = int(amount_sol * 1e9)
            if on_progress:
                await on_progress(20, "Quoting…")
            async with _AC(self.settings.solana_rpc_url) as client:
                if on_progress:
                    await on_progress(40, "Swapping…")
                await self._jup_swap(
                    client, keypair, owner, SOL_MINT, amount_raw, mint
                )
            if on_progress:
                await on_progress(100, "Done")
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            logger.warning("sniper_buy %s failed: %s", mint, exc)
            return {"ok": False, "error": str(exc)}

    async def sniper_sell(self, mint: str) -> dict:
        """Sell the entire wallet balance of a token back to SOL via Jupiter."""
        from solders.pubkey import Pubkey as _PK
        from solana.rpc.async_api import AsyncClient as _AC

        keypair = self._load_keypair()
        owner = keypair.pubkey()
        try:
            token_pub = _PK.from_string(mint)
            async with _AC(self.settings.solana_rpc_url) as client:
                token_program = await self._token_program(client, token_pub)
                ata = associated_token_address(owner, token_pub, token_program)
                amount_raw = await self._account_balance(client, ata)
                if amount_raw <= 0:
                    return {"ok": True, "skipped": True}
                await self._jup_swap(
                    client, keypair, owner, mint, amount_raw, SOL_MINT
                )
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            logger.warning("sniper_sell %s failed: %s", mint, exc)
            return {"ok": False, "error": str(exc)}

    async def _reopen(
        self,
        pos: Position,
        x_share: float,
        y_share: float,
        half_bins: int,
        active_id: int,
        total_usd: float,
        shares_profile: list[float] | None = None,
    ) -> None:
        from .dlmm_ix import (
            SPOT_BALANCED,
            bin_array_bitmap_extension_pda,
            build_add_liquidity2,
            build_add_liquidity_by_strategy2,
            build_initialize_position2,
        )
        from solders.keypair import Keypair as _Kp

        meta = await self._pool_meta(pos.pool_address)
        tx, ty = meta.get("token_x") or {}, meta.get("token_y") or {}
        tx_addr, ty_addr = tx.get("address", ""), ty.get("address", "")
        if not tx_addr or not ty_addr:
            raise ZapOutError("cannot reopen: pool token data missing")

        if tx.get("price") and ty.get("price"):
            price_x = float(tx["price"])
            price_y = float(ty["price"])
        else:
            raise ZapOutError("cannot reopen: token prices unavailable")

        dec_x = int(tx.get("decimals", 0))
        dec_y = int(ty.get("decimals", 0))

        if ty_addr == SOL_MINT:
            sol_price = price_y
        elif tx_addr == SOL_MINT:
            sol_price = price_x
        else:
            raise ZapOutError("reopen only supports SOL-denominated pools for now")

        amount_x_raw = int(total_usd * x_share / price_x * (10 ** dec_x))
        amount_y_raw = int(total_usd * y_share / price_y * (10 ** dec_y))
        x_sol_lamports = int(total_usd * x_share / sol_price * 1e9)
        y_sol_lamports = int(total_usd * y_share / sol_price * 1e9)

        keypair = self._load_keypair()
        owner = keypair.pubkey()
        from solana.rpc.async_api import AsyncClient

        async with AsyncClient(self.settings.solana_rpc_url) as client:
            token_x_mint = Pubkey.from_string(tx_addr)
            token_y_mint = Pubkey.from_string(ty_addr)
            lb_pair = Pubkey.from_string(pos.pool_address)
            token_x_program = await self._token_program(client, token_x_mint)
            token_y_program = await self._token_program(client, token_y_mint)
            ata_x = associated_token_address(owner, token_x_mint, token_x_program)
            ata_y = associated_token_address(owner, token_y_mint, token_y_program)
            reserve_x = reserve_pda(token_x_mint, lb_pair)
            reserve_y = reserve_pda(token_y_mint, lb_pair)
            bitmap_ext = await self._bitmap_addr(client, lb_pair)

            for ata, mat, prog in (
                (ata_x, token_x_mint, token_x_program),
                (ata_y, token_y_mint, token_y_program),
            ):
                if not await self._account_exists(client, ata):
                    latest = (await client.get_latest_blockhash("confirmed")).value.blockhash
                    setup = Transaction.new_with_payer(
                        [build_create_ata(owner, owner, mat, prog)], owner
                    )
                    setup.sign([keypair], latest)
                    (await client.send_raw_transaction(bytes(setup))).value

            if tx_addr != SOL_MINT and x_sol_lamports > 0:
                await self._jup_swap(client, keypair, owner, SOL_MINT, x_sol_lamports, tx_addr)
            if ty_addr != SOL_MINT and y_sol_lamports > 0:
                await self._jup_swap(client, keypair, owner, SOL_MINT, y_sol_lamports, ty_addr)

            min_bin_id = active_id - half_bins
            max_bin_id = active_id + half_bins
            width = max_bin_id - min_bin_id + 1
            bin_arrays = bin_arrays_for_range(lb_pair, min_bin_id, max_bin_id)

            new_pos = _Kp()
            latest = (await client.get_latest_blockhash("confirmed")).value.blockhash
            distribution = self._mirror_distribution(
                shares_profile, active_id, half_bins
            )
            if distribution:
                add_liquidity_ix = build_add_liquidity2(
                    position=new_pos.pubkey(),
                    lb_pair=lb_pair,
                    bin_arrays=bin_arrays,
                    token_x_mint=token_x_mint,
                    token_y_mint=token_y_mint,
                    user_token_x=ata_x,
                    user_token_y=ata_y,
                    reserve_x=reserve_x,
                    reserve_y=reserve_y,
                    sender=owner,
                    token_x_program=token_x_program,
                    token_y_program=token_y_program,
                    amount_x=max(amount_x_raw, 0),
                    amount_y=max(amount_y_raw, 0),
                    distribution=distribution,
                    bin_array_bitmap_extension=bitmap_ext,
                )
            else:
                add_liquidity_ix = build_add_liquidity_by_strategy2(
                    position=new_pos.pubkey(),
                    lb_pair=lb_pair,
                    bin_arrays=bin_arrays,
                    token_x_mint=token_x_mint,
                    token_y_mint=token_y_mint,
                    user_token_x=ata_x,
                    user_token_y=ata_y,
                    reserve_x=reserve_x,
                    reserve_y=reserve_y,
                    sender=owner,
                    token_x_program=token_x_program,
                    token_y_program=token_y_program,
                    amount_x=max(amount_x_raw, 0),
                    amount_y=max(amount_y_raw, 0),
                    active_id=active_id,
                    max_active_bin_slippage=200,
                    min_bin_id=min_bin_id,
                    max_bin_id=max_bin_id,
                    strategy_type=SPOT_BALANCED,
                    bin_array_bitmap_extension=bitmap_ext,
                )
            ixs = [
                build_initialize_position2(
                    payer=owner,
                    position=new_pos.pubkey(),
                    lb_pair=lb_pair,
                    owner=owner,
                    lower_bin_id=min_bin_id,
                    width=width,
                ),
                add_liquidity_ix,
            ]
            tx = Transaction.new_with_payer(ixs, owner)
            tx.sign([keypair, new_pos], latest)
            sim = await client.simulate_transaction(tx, commitment="confirmed")
            if sim.value.err:
                raise ZapOutError("reopen simulation failed: {}".format(sim.value.err))
            sig = (await client.send_raw_transaction(bytes(tx))).value
            await self._wait_confirmation(client, sig)

    async def _pool_active_bin(self, client, lb_pair: Pubkey) -> int:
        resp = await client.get_account_info(lb_pair, "confirmed")
        if resp.value is None:
            raise ZapOutError("pool account not found on chain")
        d = bytes(resp.value.data)
        if len(d) < 84:
            raise ZapOutError(f"pool account too small ({len(d)} bytes)")
        return int.from_bytes(d[76:80], "little", signed=True)

    async def onchain_est_pnl_pct(self, position: str, pool: str) -> float | None:
        """Coarse on-chain PnL estimate (%) for a one-sided position.

        Reads the position + pool in ONE batched RPC call (getMultipleAccounts),
        then compares the position's share-weighted bin price to the pool's
        current active-bin price. Returns None if it can't be determined (the
        caller then falls back to the API mark / refuses to confirm a loss).

        This is the fast, single-roundtrip check the SL uses to make sure the
        data-API pnlPctChange was NOT a glitch before it actually closes.
        """
        from solders.rpc.responses import RPCError
        from .dlmm_ix import decode_position_v2, MAX_BIN_PER_ARRAY

        try:
            async with AsyncClient(self.settings.solana_rpc_url) as client:
                resp = await client.get_multiple_accounts(
                    [Pubkey.from_string(pool), Pubkey.from_string(position)],
                    commitment="confirmed",
                )
                vals = (resp.value or []) if resp.value else []
                if len(vals) < 2 or vals[0] is None or vals[1] is None:
                    return None
                pool_bytes = bytes(vals[0].data)
                pos_bytes = bytes(vals[1].data)
            if len(pool_bytes) < 82 or len(pos_bytes) < 8000:
                return None
            active_id = int.from_bytes(pool_bytes[76:80], "little", signed=True)
            bin_step = int.from_bytes(pool_bytes[80:82], "little")
            if bin_step <= 0:
                return None
            dec = decode_position_v2(pos_bytes)
            if dec is None:
                return None
            lower, upper, shares = dec
            total_shares = sum(shares)
            if total_shares <= 0:
                return None
            # Only bins at or below the active bin are fillable (bid-side SOL
            # position); the position's weighted mid bin is where most of its
            # value sits in practice.
            base = 1 + bin_step / 10000.0
            filled = [i for i, s in enumerate(shares) if s > 0]
            if not filled:
                return None
            pos_bin = lower + filled[len(filled) // 2]
            pos_price = base ** (pos_bin - active_id)
            # pos_price is the position's mid-bin price relative to the active
            # bin: <1 means the position is below (bid side, in range), >1 above.
            # For a one-sided SOL bid the position's worth tracks the active bin;
            # a large move of the active bin past the position range is a real loss.
            # We express the move as a PnL %: how far the pool price has moved
            # relative to the position's placement.
            if pos_bin <= active_id:
                est = (pos_price - 1.0) * 100.0
            else:
                est = (pos_price - 1.0) * 100.0
            # Clamp to something sane (realistic -99%..+1000%).
            return max(-99.0, min(1000.0, est))
        except Exception as exc:  # noqa: BLE001
            logger.debug("onchain_est_pnl_pct failed for %s: %s", pool, exc)
            return None

    async def _bitmap_addr(self, client, lb_pair: Pubkey) -> Pubkey:
        pda = bin_array_bitmap_extension_pda(lb_pair)
        resp = await client.get_account_info(pda, "confirmed")
        if resp.value is None or str(resp.value.owner) != str(DLMM_PROGRAM_ID):
            return DLMM_PROGRAM_ID
        return pda

    async def _account_exists(self, client, address: Pubkey) -> bool:
        resp = await client.get_account_info(address, "confirmed")
        return resp.value is not None and resp.value.lamports > 0

    async def _account_balance(self, client, address: Pubkey) -> int:
        resp = await client.get_token_account_balance(address, "confirmed")
        if resp.value:
            return int(resp.value.amount)
        return 0

    async def _jupiter_quote(
        self, input_mint: str, output_mint: str, amount: int, slippage_bps: int = 300
    ) -> dict:
        params = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": amount,
            "slippageBps": slippage_bps,
        }
        resp = await self._http.get(f"{self.settings.jupiter_quote_url}/quote", params=params)
        resp.raise_for_status()
        return resp.json()

    async def _wait_confirmation(
        self, client, sig, timeout_sec: float = 60.0, poll_sec: float = 0.3
    ) -> None:
        import asyncio

        elapsed = 0.0
        while elapsed < timeout_sec:
            statuses = await client.get_signature_statuses([sig])
            if statuses.value and statuses.value[0] is not None:
                if statuses.value[0].err:
                    raise ZapOutError("transaction failed: {}".format(statuses.value[0].err))
                return
            await asyncio.sleep(poll_sec)
            elapsed += poll_sec
        raise ZapOutError("transaction did not confirm in time")
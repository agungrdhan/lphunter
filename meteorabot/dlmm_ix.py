from __future__ import annotations

import struct
from typing import Iterable

from solders.instruction import AccountMeta, Instruction
from solders.pubkey import Pubkey

DLMM_PROGRAM_ID = Pubkey.from_string(
    "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo"
)
TOKEN_PROGRAM_ID = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
TOKEN_2022_PROGRAM_ID = Pubkey.from_string("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
MEMO_PROGRAM_ID = Pubkey.from_string("MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr")
ASSOCIATED_TOKEN_PROGRAM_ID = Pubkey.from_string(
    "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
)
SYSTEM_PROGRAM_ID = Pubkey.from_string("11111111111111111111111111111111")

MAX_BIN_PER_ARRAY = 70
REMOVE_LIQUIDITY2_DISC = bytes([230, 215, 82, 127, 241, 101, 227, 146])
CLAIM_FEE2_DISC = bytes([112, 191, 101, 171, 28, 144, 127, 187])
CLOSE_POSITION2_DISC = bytes([174, 90, 35, 115, 186, 40, 147, 226])
CREATE_ATA_DISC = bytes([0, 0, 0, 0, 0, 0, 0, 0])
INITIALIZE_POSITION2_DISC = bytes([143, 19, 242, 145, 213, 15, 104, 115])
ADD_LIQUIDITY_BY_STRATEGY2_DISC = bytes([3, 221, 149, 218, 111, 141, 118, 213])
ADD_LIQUIDITY2_DISC = bytes([228, 162, 78, 28, 70, 219, 116, 115])
REMOVE_LIQUIDITY_BY_RANGE2_DISC = bytes([204, 2, 195, 145, 53, 145, 145, 205])
ADD_LIQUIDITY_BY_WEIGHT2_DISC = bytes([209, 59, 63, 91, 111, 200, 153, 228])
ADD_LIQUIDITY_ONE_SIDE_DISC = bytes([94, 155, 103, 151, 70, 95, 220, 165])
ADD_LIQUIDITY_BY_STRATEGY_ONE_SIDE_DISC = bytes([41, 5, 238, 175, 100, 225, 6, 205])
INCREASE_POSITION_LENGTH2_DISC = bytes([255, 210, 204, 71, 115, 137, 225, 113])

BPS_POSITION_TO_REMOVE = 10000

SPOT_ONE_SIDE = 0
CURVE_ONE_SIDE = 1
BID_ASK_ONE_SIDE = 2
SPOT_BALANCED = 3
CURVE_BALANCED = 4
BID_ASK_BALANCED = 5
SPOT_IMBALANCED = 6
CURVE_IMBALANCED = 7
BID_ASK_IMBALANCED = 8


def bin_id_to_bin_array_index(bin_id: int) -> int:
    return bin_id // MAX_BIN_PER_ARRAY


def get_bin_array_lower_upper_bin_id(index: int) -> tuple[int, int]:
    lower = index * MAX_BIN_PER_ARRAY
    return lower, lower + MAX_BIN_PER_ARRAY - 1


def bin_array_pda(lb_pair: Pubkey, index: int) -> Pubkey:
    return Pubkey.find_program_address(
        [b"bin_array", bytes(lb_pair), struct.pack("<q", index)], DLMM_PROGRAM_ID
    )[0]


def bin_arrays_for_range(
    lb_pair: Pubkey, lower_bin_id: int, upper_bin_id: int
) -> list[Pubkey]:
    lower_idx = bin_id_to_bin_array_index(lower_bin_id)
    upper_idx = bin_id_to_bin_array_index(upper_bin_id)
    return [bin_array_pda(lb_pair, i) for i in range(lower_idx, upper_idx + 1)]


def bin_array_ranges(
    lb_pair: Pubkey, lower_bin_id: int, upper_bin_id: int
) -> list[tuple[int, int, Pubkey]]:
    result: list[tuple[int, int, Pubkey]] = []
    cur = lower_bin_id
    while cur <= upper_bin_id:
        idx = bin_id_to_bin_array_index(cur)
        arr_lo, arr_hi = get_bin_array_lower_upper_bin_id(idx)
        hi = min(upper_bin_id, arr_hi)
        result.append((cur, hi, bin_array_pda(lb_pair, idx)))
        cur = hi + 1
    return result


def bin_range_chunks(
    lower_bin_id: int, upper_bin_id: int, max_bins: int = 35
) -> list[tuple[int, int]]:
    chunks: list[tuple[int, int]] = []
    cur = lower_bin_id
    while cur <= upper_bin_id:
        hi = min(upper_bin_id, cur + max_bins - 1)
        chunks.append((cur, hi))
        cur = hi + 1
    return chunks


def bin_array_bitmap_extension_pda(lb_pair: Pubkey) -> Pubkey:
    return Pubkey.find_program_address([b"bitmap", bytes(lb_pair)], DLMM_PROGRAM_ID)[0]


def reserve_pda(token_mint: Pubkey, lb_pair: Pubkey) -> Pubkey:
    return Pubkey.find_program_address([bytes(lb_pair), bytes(token_mint)], DLMM_PROGRAM_ID)[0]


def event_authority_pda() -> Pubkey:
    return Pubkey.find_program_address([b"__event_authority"], DLMM_PROGRAM_ID)[0]


def associated_token_address(owner: Pubkey, mint: Pubkey, token_program: Pubkey) -> Pubkey:
    return Pubkey.find_program_address(
        [bytes(owner), bytes(token_program), bytes(mint)],
        ASSOCIATED_TOKEN_PROGRAM_ID,
    )[0]


def _u16(value: int) -> bytes:
    return struct.pack("<H", value)


def _i32(value: int) -> bytes:
    return struct.pack("<i", value)


def _u32(value: int) -> bytes:
    return struct.pack("<I", value)


def _u64(value: int) -> bytes:
    return struct.pack("<Q", value)


def _i128(value: int) -> bytes:
    return struct.pack("<q", value)


def empty_remaining_accounts_info() -> bytes:
    return _u32(0)


def build_initialize_position2(
    payer: Pubkey,
    position: Pubkey,
    lb_pair: Pubkey,
    owner: Pubkey,
    lower_bin_id: int,
    width: int,
) -> Instruction:
    data = INITIALIZE_POSITION2_DISC + _i32(lower_bin_id) + _i32(width)
    metas = [
        AccountMeta(payer, True, True),
        AccountMeta(position, True, True),
        AccountMeta(lb_pair, False, False),
        AccountMeta(owner, True, False),
        AccountMeta(SYSTEM_PROGRAM_ID, False, False),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    return Instruction(DLMM_PROGRAM_ID, data, metas)


def build_add_liquidity_by_strategy2(
    position: Pubkey,
    lb_pair: Pubkey,
    bin_arrays: Iterable[Pubkey],
    token_x_mint: Pubkey,
    token_y_mint: Pubkey,
    user_token_x: Pubkey,
    user_token_y: Pubkey,
    reserve_x: Pubkey,
    reserve_y: Pubkey,
    sender: Pubkey,
    token_x_program: Pubkey,
    token_y_program: Pubkey,
    amount_x: int,
    amount_y: int,
    active_id: int,
    max_active_bin_slippage: int,
    min_bin_id: int,
    max_bin_id: int,
    strategy_type: int = SPOT_BALANCED,
    parameteres: bytes = b"\x00" * 64,
    bin_array_bitmap_extension: Pubkey = SYSTEM_PROGRAM_ID,
) -> Instruction:
    data = (
        ADD_LIQUIDITY_BY_STRATEGY2_DISC
        + _u64(amount_x)
        + _u64(amount_y)
        + _i32(active_id)
        + _i32(max_active_bin_slippage)
        + _i32(min_bin_id)
        + _i32(max_bin_id)
        + bytes([strategy_type & 0xFF])
        + parameteres[:64].ljust(64, b"\x00")
        + empty_remaining_accounts_info()
    )
    metas = [
        AccountMeta(position, False, True),
        AccountMeta(lb_pair, False, True),
        AccountMeta(bin_array_bitmap_extension, False, True),
        AccountMeta(user_token_x, False, True),
        AccountMeta(user_token_y, False, True),
        AccountMeta(reserve_x, False, True),
        AccountMeta(reserve_y, False, True),
        AccountMeta(token_x_mint, False, False),
        AccountMeta(token_y_mint, False, False),
        AccountMeta(sender, True, False),
        AccountMeta(token_x_program, False, False),
        AccountMeta(token_y_program, False, False),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    for arr in bin_arrays:
        metas.append(AccountMeta(arr, False, True))
    return Instruction(DLMM_PROGRAM_ID, data, metas)


def build_remove_liquidity2(
    position: Pubkey,
    lb_pair: Pubkey,
    bin_arrays: Iterable[Pubkey],
    token_x_mint: Pubkey,
    token_y_mint: Pubkey,
    user_token_x: Pubkey,
    user_token_y: Pubkey,
    reserve_x: Pubkey,
    reserve_y: Pubkey,
    sender: Pubkey,
    token_x_program: Pubkey,
    token_y_program: Pubkey,
    remove_bins: Iterable[tuple[int, int]],
    bin_array_bitmap_extension: Pubkey = SYSTEM_PROGRAM_ID,
) -> Instruction:
    bins = list(remove_bins)
    reductions = b"".join(_i32(bin_id) + _u16(bps) for bin_id, bps in bins)
    data = (
        REMOVE_LIQUIDITY2_DISC
        + _u32(len(bins))
        + reductions
        + empty_remaining_accounts_info()
    )
    metas = [
        AccountMeta(position, False, True),
        AccountMeta(lb_pair, False, True),
        AccountMeta(bin_array_bitmap_extension, False, True),
        AccountMeta(user_token_x, False, True),
        AccountMeta(user_token_y, False, True),
        AccountMeta(reserve_x, False, True),
        AccountMeta(reserve_y, False, True),
        AccountMeta(token_x_mint, False, False),
        AccountMeta(token_y_mint, False, False),
        AccountMeta(sender, True, False),
        AccountMeta(token_x_program, False, False),
        AccountMeta(token_y_program, False, False),
        AccountMeta(MEMO_PROGRAM_ID, False, False),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    for arr in bin_arrays:
        metas.append(AccountMeta(arr, False, True))
    return Instruction(DLMM_PROGRAM_ID, data, metas)


def build_remove_liquidity_by_range2(
    position: Pubkey,
    lb_pair: Pubkey,
    bin_arrays: Iterable[Pubkey],
    token_x_mint: Pubkey,
    token_y_mint: Pubkey,
    user_token_x: Pubkey,
    user_token_y: Pubkey,
    reserve_x: Pubkey,
    reserve_y: Pubkey,
    sender: Pubkey,
    token_x_program: Pubkey,
    token_y_program: Pubkey,
    from_bin_id: int,
    to_bin_id: int,
    bps_to_remove: int,
    bin_array_bitmap_extension: Pubkey = SYSTEM_PROGRAM_ID,
) -> Instruction:
    data = (
        REMOVE_LIQUIDITY_BY_RANGE2_DISC
        + _i32(from_bin_id)
        + _i32(to_bin_id)
        + _u16(bps_to_remove & 0xFFFF)
        + empty_remaining_accounts_info()
    )
    metas = [
        AccountMeta(position, False, True),
        AccountMeta(lb_pair, False, True),
        AccountMeta(bin_array_bitmap_extension, False, True),
        AccountMeta(user_token_x, False, True),
        AccountMeta(user_token_y, False, True),
        AccountMeta(reserve_x, False, True),
        AccountMeta(reserve_y, False, True),
        AccountMeta(token_x_mint, False, False),
        AccountMeta(token_y_mint, False, False),
        AccountMeta(sender, True, False),
        AccountMeta(token_x_program, False, False),
        AccountMeta(token_y_program, False, False),
        AccountMeta(MEMO_PROGRAM_ID, False, False),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    for arr in bin_arrays:
        metas.append(AccountMeta(arr, False, True))
    return Instruction(DLMM_PROGRAM_ID, data, metas)


def build_add_liquidity_by_weight2(
    position: Pubkey,
    lb_pair: Pubkey,
    bin_arrays: Iterable[Pubkey],
    token_x_mint: Pubkey,
    token_y_mint: Pubkey,
    user_token_x: Pubkey,
    user_token_y: Pubkey,
    reserve_x: Pubkey,
    reserve_y: Pubkey,
    sender: Pubkey,
    token_x_program: Pubkey,
    token_y_program: Pubkey,
    amount_x: int,
    amount_y: int,
    active_id: int,
    max_active_bin_slippage: int,
    distribution: Iterable[tuple[int, int]],
    bin_array_bitmap_extension: Pubkey = SYSTEM_PROGRAM_ID,
) -> Instruction:
    dist_list = list(distribution)
    dist_bytes = b"".join(_i32(bin_id) + _u16(weight) for bin_id, weight in dist_list)
    data = (
        ADD_LIQUIDITY_BY_WEIGHT2_DISC
        + _u64(amount_x)
        + _u64(amount_y)
        + _i32(active_id)
        + _i32(max_active_bin_slippage)
        + _u32(len(dist_list))
        + dist_bytes
        + empty_remaining_accounts_info()
    )
    metas = [
        AccountMeta(position, False, True),
        AccountMeta(lb_pair, False, True),
        AccountMeta(bin_array_bitmap_extension, False, True),
        AccountMeta(user_token_x, False, True),
        AccountMeta(user_token_y, False, True),
        AccountMeta(reserve_x, False, True),
        AccountMeta(reserve_y, False, True),
        AccountMeta(token_x_mint, False, False),
        AccountMeta(token_y_mint, False, False),
        AccountMeta(sender, True, False),
        AccountMeta(token_x_program, False, False),
        AccountMeta(token_y_program, False, False),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    for arr in bin_arrays:
        metas.append(AccountMeta(arr, False, True))
    return Instruction(DLMM_PROGRAM_ID, data, metas)


def build_add_liquidity_one_side(
    position: Pubkey,
    lb_pair: Pubkey,
    bin_array_lower: Pubkey,
    bin_array_upper: Pubkey,
    user_token: Pubkey,
    reserve: Pubkey,
    token_mint: Pubkey,
    sender: Pubkey,
    token_program: Pubkey,
    bin_array_bitmap_extension: Pubkey = SYSTEM_PROGRAM_ID,
    amount: int = 0,
    active_id: int = 0,
    max_active_bin_slippage: int = 200,
    distribution: Iterable[tuple[int, int]] | None = None,
) -> Instruction:
    dist_list = list(distribution or [])
    dist_bytes = b"".join(_i32(bin_id) + _u16(weight) for bin_id, weight in dist_list)
    data = (
        ADD_LIQUIDITY_ONE_SIDE_DISC
        + _u64(amount)
        + _i32(active_id)
        + _i32(max_active_bin_slippage)
        + _u32(len(dist_list))
        + dist_bytes
    )
    metas = [
        AccountMeta(position, False, True),
        AccountMeta(lb_pair, False, True),
        AccountMeta(bin_array_bitmap_extension, False, True),
        AccountMeta(user_token, False, True),
        AccountMeta(reserve, False, True),
        AccountMeta(token_mint, False, False),
        AccountMeta(bin_array_lower, False, True),
        AccountMeta(bin_array_upper, False, True),
        AccountMeta(sender, True, False),
        AccountMeta(token_program, False, False),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    return Instruction(DLMM_PROGRAM_ID, data, metas)


def build_add_liquidity_by_strategy_one_side(
    position: Pubkey,
    lb_pair: Pubkey,
    bin_array_lower: Pubkey,
    bin_array_upper: Pubkey,
    user_token: Pubkey,
    reserve: Pubkey,
    token_mint: Pubkey,
    sender: Pubkey,
    token_program: Pubkey,
    bin_array_bitmap_extension: Pubkey = SYSTEM_PROGRAM_ID,
    amount: int = 0,
    active_id: int = 0,
    max_active_bin_slippage: int = 200,
    min_bin_id: int = 0,
    max_bin_id: int = 0,
    strategy_type: int = SPOT_ONE_SIDE,
    parameteres: bytes = b"\x00" * 64,
    bin_arrays: Iterable[Pubkey] = (),
) -> Instruction:
    data = (
        ADD_LIQUIDITY_BY_STRATEGY_ONE_SIDE_DISC
        + _u64(amount)
        + _i32(active_id)
        + _i32(max_active_bin_slippage)
        + _i32(min_bin_id)
        + _i32(max_bin_id)
        + bytes([strategy_type & 0xFF])
        + parameteres[:64].ljust(64, b"\x00")
    )
    metas = [
        AccountMeta(position, False, True),
        AccountMeta(lb_pair, False, True),
        AccountMeta(bin_array_bitmap_extension, False, True),
        AccountMeta(user_token, False, True),
        AccountMeta(reserve, False, True),
        AccountMeta(token_mint, False, False),
        AccountMeta(bin_array_lower, False, True),
        AccountMeta(bin_array_upper, False, True),
        AccountMeta(sender, True, False),
        AccountMeta(token_program, False, False),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    for arr in bin_arrays:
        metas.append(AccountMeta(arr, False, True))
    return Instruction(DLMM_PROGRAM_ID, data, metas)


def build_increase_position_length2(
    funder: Pubkey,
    lb_pair: Pubkey,
    position: Pubkey,
    owner: Pubkey,
    minimum_upper_bin_id: int,
) -> Instruction:
    data = INCREASE_POSITION_LENGTH2_DISC + struct.pack("<i", minimum_upper_bin_id)
    metas = [
        AccountMeta(funder, True, True),
        AccountMeta(lb_pair, False, False),
        AccountMeta(position, False, True),
        AccountMeta(owner, True, False),
        AccountMeta(SYSTEM_PROGRAM_ID, False, False),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    return Instruction(DLMM_PROGRAM_ID, data, metas)


def build_claim_fee2(
    lb_pair: Pubkey,
    position: Pubkey,
    sender: Pubkey,
    reserve_x: Pubkey,
    reserve_y: Pubkey,
    user_token_x: Pubkey,
    user_token_y: Pubkey,
    token_x_mint: Pubkey,
    token_y_mint: Pubkey,
    token_x_program: Pubkey,
    token_y_program: Pubkey,
    lower_bin_id: int,
    upper_bin_id: int,
    bin_arrays: Iterable[Pubkey] | None = None,
) -> Instruction:
    data = (
        CLAIM_FEE2_DISC
        + _i32(lower_bin_id)
        + _i32(upper_bin_id)
        + empty_remaining_accounts_info()
    )
    metas = [
        AccountMeta(lb_pair, False, True),
        AccountMeta(position, False, True),
        AccountMeta(sender, True, False),
        AccountMeta(reserve_x, False, True),
        AccountMeta(reserve_y, False, True),
        AccountMeta(user_token_x, False, True),
        AccountMeta(user_token_y, False, True),
        AccountMeta(token_x_mint, False, False),
        AccountMeta(token_y_mint, False, False),
        AccountMeta(token_x_program, False, False),
        AccountMeta(token_y_program, False, False),
        AccountMeta(MEMO_PROGRAM_ID, False, False),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    for arr in bin_arrays or []:
        metas.append(AccountMeta(arr, False, True))
    return Instruction(DLMM_PROGRAM_ID, data, metas)


def build_close_position2(
    position: Pubkey, sender: Pubkey, rent_receiver: Pubkey
) -> Instruction:
    data = CLOSE_POSITION2_DISC
    metas = [
        AccountMeta(position, False, True),
        AccountMeta(sender, True, False),
        AccountMeta(rent_receiver, False, True),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    return Instruction(DLMM_PROGRAM_ID, data, metas)


def build_create_ata(
    funder: Pubkey, owner: Pubkey, mint: Pubkey, token_program: Pubkey
) -> Instruction:
    from spl.token.instructions import create_idempotent_associated_token_account

    return create_idempotent_associated_token_account(funder, owner, mint, token_program)


def build_sync_native(account: Pubkey) -> Instruction:
    from spl.token.instructions import SyncNativeParams, sync_native

    return sync_native(SyncNativeParams(program_id=TOKEN_PROGRAM_ID, account=account))


def build_add_liquidity2(
    position: Pubkey,
    lb_pair: Pubkey,
    bin_arrays: Iterable[Pubkey],
    token_x_mint: Pubkey,
    token_y_mint: Pubkey,
    user_token_x: Pubkey,
    user_token_y: Pubkey,
    reserve_x: Pubkey,
    reserve_y: Pubkey,
    sender: Pubkey,
    token_x_program: Pubkey,
    token_y_program: Pubkey,
    amount_x: int,
    amount_y: int,
    distribution: Iterable[tuple[int, int, int]],
    bin_array_bitmap_extension: Pubkey = SYSTEM_PROGRAM_ID,
) -> Instruction:
    dist_list = list(distribution)
    dist_bytes = b"".join(
        _i32(bin_id) + _u16(dx) + _u16(dy) for bin_id, dx, dy in dist_list
    )
    data = (
        ADD_LIQUIDITY2_DISC
        + _u64(amount_x)
        + _u64(amount_y)
        + _u32(len(dist_list))
        + dist_bytes
        + empty_remaining_accounts_info()
    )
    metas = [
        AccountMeta(position, False, True),
        AccountMeta(lb_pair, False, True),
        AccountMeta(bin_array_bitmap_extension, False, True),
        AccountMeta(user_token_x, False, True),
        AccountMeta(user_token_y, False, True),
        AccountMeta(reserve_x, False, True),
        AccountMeta(reserve_y, False, True),
        AccountMeta(token_x_mint, False, False),
        AccountMeta(token_y_mint, False, False),
        AccountMeta(sender, True, False),
        AccountMeta(token_x_program, False, False),
        AccountMeta(token_y_program, False, False),
        AccountMeta(event_authority_pda(), False, False),
        AccountMeta(DLMM_PROGRAM_ID, False, False),
    ]
    for arr in bin_arrays:
        metas.append(AccountMeta(arr, False, True))
    return Instruction(DLMM_PROGRAM_ID, data, metas)


POSITION_V2_DISC = bytes([117, 176, 212, 199, 245, 180, 133, 182])
_POSITION_SHARES_OFFSET = 72
_POSITION_LOWER_BIN_OFFSET = 7912


def decode_position_v2(data: bytes) -> tuple[int, int, list[int]] | None:
    if len(data) < _POSITION_LOWER_BIN_OFFSET + 8 or data[:8] != POSITION_V2_DISC:
        return None
    lower, upper = struct.unpack_from("<ii", data, _POSITION_LOWER_BIN_OFFSET)
    shares = []
    for i in range(70):
        off = _POSITION_SHARES_OFFSET + i * 16
        low, high = struct.unpack_from("<QQ", data, off)
        shares.append(low | (high << 64))
    return lower, upper, shares


def share_weights(shares: list[int]) -> list[float]:
    total = sum(shares)
    if total <= 0:
        return []
    return [s / total for s in shares]
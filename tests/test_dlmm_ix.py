import struct

from solders.instruction import AccountMeta
from solders.pubkey import Pubkey

from meteorabot.dlmm_ix import (
    DLMM_PROGRAM_ID,
    SPOT_BALANCED,
    bin_arrays_for_range,
    bin_id_to_bin_array_index,
    build_add_liquidity2,
    build_add_liquidity_by_strategy2,
    build_initialize_position2,
    build_remove_liquidity2,
    decode_position_v2,
    event_authority_pda,
    get_bin_array_lower_upper_bin_id,
    reserve_pda,
    share_weights,
)

PAIR = Pubkey.from_string("ARwi1S4DaiTG5DX7S4M4ZsrXqpMD1MrTmbu9ue2tpmEq")
X = Pubkey.from_string("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
Y = Pubkey.from_string("So11111111111111111111111111111111111111112")


def test_bin_id_to_index_positive():
    assert bin_id_to_bin_array_index(0) == 0
    assert bin_id_to_bin_array_index(69) == 0
    assert bin_id_to_bin_array_index(70) == 1
    assert bin_id_to_bin_array_index(139) == 1
    assert bin_id_to_bin_array_index(140) == 2


def test_bin_id_to_index_negative():
    assert bin_id_to_bin_array_index(-1) == -1
    assert bin_id_to_bin_array_index(-69) == -1
    assert bin_id_to_bin_array_index(-70) == -1
    assert bin_id_to_bin_array_index(-71) == -2
    assert bin_id_to_bin_array_index(-140) == -2


def test_index_range_roundtrip():
    for idx in range(-3, 4):
        lo, hi = get_bin_array_lower_upper_bin_id(idx)
        assert bin_id_to_bin_array_index(lo) == idx
        assert bin_id_to_bin_array_index(hi) == idx


def test_bin_arrays_for_range():
    arrays = bin_arrays_for_range(PAIR, -1, 139)
    assert len(arrays) == 3
    assert arrays[0] == bin_arrays_for_range(PAIR, -1, -1)[0]
    assert arrays[-1] == bin_arrays_for_range(PAIR, 139, 139)[0]


def test_event_authority_is_pda():
    pda, _bump = Pubkey.find_program_address(
        [b"__event_authority"], DLMM_PROGRAM_ID
    )
    assert event_authority_pda() == pda


def test_reserve_pda():
    r = reserve_pda(X, PAIR)
    expected, _ = Pubkey.find_program_address([bytes(PAIR), bytes(X)], DLMM_PROGRAM_ID)
    assert r == expected


def test_initialize_position2_data():
    ix = build_initialize_position2(
        payer=X,
        position=Pubkey.from_string("Cs9VeZMgdG1vNPTzYQ7LkiGkZwDx8YKAvSp1cS4fErwQ"),
        lb_pair=PAIR,
        owner=X,
        lower_bin_id=-10,
        width=21,
    )
    data = bytes(ix.data)
    assert data[:8] == bytes([143, 19, 242, 145, 213, 15, 104, 115])
    assert struct.unpack("<i", data[8:12])[0] == -10
    assert struct.unpack("<i", data[12:16])[0] == 21


def test_add_liquidity_by_strategy2_data():
    ix = build_add_liquidity_by_strategy2(
        position=X,
        lb_pair=PAIR,
        bin_arrays=bin_arrays_for_range(PAIR, 0, 69),
        token_x_mint=X,
        token_y_mint=Y,
        user_token_x=X,
        user_token_y=Y,
        reserve_x=reserve_pda(X, PAIR),
        reserve_y=reserve_pda(Y, PAIR),
        sender=X,
        token_x_program=Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"),
        token_y_program=Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"),
        amount_x=1000000,
        amount_y=500000000,
        active_id=14,
        max_active_bin_slippage=200,
        min_bin_id=0,
        max_bin_id=69,
        strategy_type=SPOT_BALANCED,
        parameteres=b"\x64\x64" + b"\x00" * 62,
    )
    data = bytes(ix.data)
    assert data[:8] == bytes([3, 221, 149, 218, 111, 141, 118, 213])
    assert struct.unpack("<Q", data[8:16])[0] == 1000000
    assert struct.unpack("<Q", data[16:24])[0] == 500000000
    assert struct.unpack("<i", data[24:28])[0] == 14
    assert struct.unpack("<i", data[28:32])[0] == 200
    assert struct.unpack("<i", data[32:36])[0] == 0
    assert struct.unpack("<i", data[36:40])[0] == 69
    assert data[40] == SPOT_BALANCED
    assert data[41:43] == b"\x64\x64"


def test_remove_liquidity2_data():
    ix = build_remove_liquidity2(
        position=Pubkey.from_string("11111111111111111111111111111111"),
        lb_pair=PAIR,
        bin_arrays=bin_arrays_for_range(PAIR, 0, 69),
        token_x_mint=X,
        token_y_mint=Y,
        user_token_x=X,
        user_token_y=Y,
        reserve_x=reserve_pda(X, PAIR),
        reserve_y=reserve_pda(Y, PAIR),
        sender=X,
        token_x_program=Pubkey.from_string(
            "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
        ),
        token_y_program=Pubkey.from_string(
            "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
        ),
        remove_bins=[(bin_id, 10000) for bin_id in range(0, 70)],
        bin_array_bitmap_extension=Pubkey.from_string('11111111111111111111111111111111'),
    )
    data = bytes(ix.data)
    assert data[:8] == bytes([230, 215, 82, 127, 241, 101, 227, 146])
    count = struct.unpack("<I", data[8:12])[0]
    assert count == 70
    assert len(data) == 12 + count * 6 + 4
    assert any(isinstance(m, AccountMeta) for m in ix.accounts)

def _synthetic_position_v2(lower=-366, upper=-266, shares=None):
    import struct as _s
    buf = bytearray(8120)
    buf[:8] = bytes([117, 176, 212, 199, 245, 180, 133, 182])
    for i in range(70):
        low = (shares[i] if shares else 0) & 0xFFFFFFFFFFFFFFFF
        high = ((shares[i] if shares else 0) >> 64) & 0xFFFFFFFFFFFFFFFF
        off = 72 + i * 16
        buf[off:off + 16] = _s.pack("<QQ", low, high)
    _s.pack_into("<i", buf, 7912, lower)
    _s.pack_into("<i", buf, 7916, upper)
    return bytes(buf)


def test_decode_position_v2():
    data = _synthetic_position_v2(shares=[10, 20, 0, 70] + [0] * 66)
    lower, upper, shares = decode_position_v2(data)
    assert (lower, upper) == (-366, -266)
    assert shares[0] == 10 and shares[1] == 20 and sum(shares) == 100


def test_share_weights_and_mirror():
    data = _synthetic_position_v2(shares=[100, 300, 0, 600] + [0] * 66)
    _l, _u, shares = decode_position_v2(data)
    w = share_weights(shares)
    assert abs(sum(w) - 1.0) < 1e-9
    from meteorabot.zapper import ZapOutExecutor

    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    dist = ex._mirror_distribution(list(w), active_id=0, half_bins=2)
    bins = [d[0] for d in dist]
    assert bins[0] == -2
    assert len(bins) == 3  # -2, -1, 0 (index 2 weight is 0 -> skipped)
    assert all(d[1] == d[2] for d in dist)
    total_dx = sum(d[1] for d in dist)
    assert abs(sum(d[1] for d in dist) - 10000) <= 3
    assert all(d[1] == d[2] for d in dist)


def test_add_liquidity2_data():
    ix = build_add_liquidity2(
        position=X,
        lb_pair=PAIR,
        bin_arrays=bin_arrays_for_range(PAIR, -1, 1),
        token_x_mint=X,
        token_y_mint=Y,
        user_token_x=X,
        user_token_y=Y,
        reserve_x=reserve_pda(X, PAIR),
        reserve_y=reserve_pda(Y, PAIR),
        sender=X,
        token_x_program=Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"),
        token_y_program=Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"),
        amount_x=1234567890,
        amount_y=987654321,
        distribution=[(-1, 2500, 2500), (0, 5000, 5000), (1, 2500, 2500)],
    )
    data = bytes(ix.data)
    assert data[:8] == bytes([228, 162, 78, 28, 70, 219, 116, 115])
    assert struct.unpack("<Q", data[8:16])[0] == 1234567890
    assert struct.unpack("<Q", data[16:24])[0] == 987654321
    assert struct.unpack("<I", data[24:28])[0] == 3


def test_strategy_weights_sum_to_10000():
    from meteorabot.zapper import ZapOutExecutor

    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    for strat in ("spot", "curve", "bidask"):
        d = ex.strategy_weights(strat, active_id=25, min_bin=0, max_bin=49)
        assert len(d) == 50
        assert sum(w for _, w in d) == 10000


def test_bin_id_from_price():
    from meteorabot.zapper import ZapOutExecutor

    ex = ZapOutExecutor.__new__(ZapOutExecutor)
    assert ex.bin_id_from_price(1.0, 1) == 0
    assert ex.bin_id_from_price(2.0, 1) > 0
    assert ex.bin_id_from_price(0.5, 1) < 0
    assert ex.bin_id_from_price(0, 10) == 0


def test_add_liquidity_one_side_data():
    from meteorabot.dlmm_ix import build_add_liquidity_one_side

    arr = bin_arrays_for_range(PAIR, 0, 69)[0]
    ix = build_add_liquidity_one_side(
        position=X,
        lb_pair=PAIR,
        bin_array_lower=arr,
        bin_array_upper=arr,
        bin_array_bitmap_extension=DLMM_PROGRAM_ID,
        user_token=Y,
        reserve=reserve_pda(Y, PAIR),
        token_mint=Y,
        sender=X,
        token_program=Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"),
        amount=1_000_000_000,
        active_id=14,
        max_active_bin_slippage=200,
        distribution=[(14, 10000)],
    )
    data = bytes(ix.data)
    assert data[:8] == bytes([94, 155, 103, 151, 70, 95, 220, 165])
    assert struct.unpack("<Q", data[8:16])[0] == 1_000_000_000
    assert struct.unpack("<i", data[16:20])[0] == 14
    assert struct.unpack("<i", data[20:24])[0] == 200
    assert struct.unpack("<I", data[24:28])[0] == 1
    assert struct.unpack("<i", data[28:32])[0] == 14
    assert struct.unpack("<H", data[32:34])[0] == 10000
    assert ix.program_id == DLMM_PROGRAM_ID
    metas = ix.accounts
    assert len(metas) == 12
    assert metas[0].is_writable and metas[8].is_signer


def test_add_liquidity_by_strategy_one_side_data():
    from meteorabot.dlmm_ix import (
        BID_ASK_ONE_SIDE,
        build_add_liquidity_by_strategy_one_side,
    )

    arr = bin_arrays_for_range(PAIR, 0, 69)[0]
    params = b"\x64\x64" + b"\x00" * 62
    ix = build_add_liquidity_by_strategy_one_side(
        position=X,
        lb_pair=PAIR,
        bin_array_lower=arr,
        bin_array_upper=arr,
        bin_array_bitmap_extension=DLMM_PROGRAM_ID,
        user_token=Y,
        reserve=reserve_pda(Y, PAIR),
        token_mint=Y,
        sender=X,
        token_program=Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"),
        amount=1_000_000_000,
        active_id=14,
        max_active_bin_slippage=200,
        min_bin_id=10,
        max_bin_id=14,
        strategy_type=BID_ASK_ONE_SIDE,
        parameteres=params,
    )
    data = bytes(ix.data)
    assert data[:8] == bytes([41, 5, 238, 175, 100, 225, 6, 205])
    assert struct.unpack("<Q", data[8:16])[0] == 1_000_000_000
    assert struct.unpack("<i", data[16:20])[0] == 14
    assert struct.unpack("<i", data[20:24])[0] == 200
    assert struct.unpack("<i", data[24:28])[0] == 10
    assert struct.unpack("<i", data[28:32])[0] == 14
    assert data[32] == BID_ASK_ONE_SIDE
    assert data[33:97] == params[:64]
    assert len(ix.accounts) == 12


def test_increase_position_length2_data():
    from meteorabot.dlmm_ix import build_increase_position_length2

    ix = build_increase_position_length2(
        funder=X, lb_pair=PAIR, position=X, owner=X, minimum_upper_bin_id=120
    )
    data = bytes(ix.data)
    assert data[:8] == bytes([255, 210, 204, 71, 115, 137, 225, 113])
    assert struct.unpack("<i", data[8:12])[0] == 120
    assert ix.program_id == DLMM_PROGRAM_ID
    assert len(ix.accounts) == 7
    assert ix.accounts[0].is_signer and ix.accounts[3].is_signer

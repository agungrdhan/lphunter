from __future__ import annotations

from pathlib import Path

from solders.keypair import Keypair

from meteorabot.store import Store
from meteorabot.wallet import WalletError, WalletStore


def make_store(tmp_path) -> Store:
    return Store(Path(tmp_path) / "state.json")


def test_add_switch_remove_rename(tmp_path):
    st = make_store(tmp_path)
    ws = WalletStore(st, "testpass")
    k1 = Keypair()
    k2 = Keypair()
    ws.add("main", k1)
    ws.add("alt", k2)
    ws.set_active("main")
    assert ws.wallets() == ["alt", "main"]
    assert ws.active_address() == str(k1.pubkey())
    assert ws.active_keypair().pubkey() == k1.pubkey()

    ws.set_active("alt")
    assert ws.active_address() == str(k2.pubkey())
    assert ws.active_keypair().pubkey() == k2.pubkey()

    ws.remove("alt")
    assert ws.active_name() is None  # active cleared when removed
    assert ws.wallets() == ["main"]

    ws.add("x", Keypair())
    ws.rename("x", "renamed")
    assert ws.wallets() == ["main", "renamed"]


def test_add_from_secret_roundtrip(tmp_path):
    from solders.keypair import Keypair

    kp = Keypair()
    secret_json = str(list(bytes(kp)))
    st = make_store(tmp_path)
    ws = WalletStore(st, "pw")
    loaded = ws.add_from_secret("main", secret_json)
    assert loaded.pubkey() == kp.pubkey()
    ws.set_active("main")
    assert ws.active_keypair().pubkey() == kp.pubkey()


def test_wrong_passphrase_fails(tmp_path):
    from solders.keypair import Keypair

    st = make_store(tmp_path)
    ws = WalletStore(st, "correct")
    ws.add("main", Keypair())
    ws.set_active("main")
    bad = WalletStore(st, "wrong")
    try:
        bad.active_keypair()
        assert False, "wrong passphrase must fail"
    except WalletError:
        pass


def test_remove_missing_raises(tmp_path):
    from solders.keypair import Keypair

    st = make_store(tmp_path)
    ws = WalletStore(st, "pw")
    ws.add("main", Keypair())
    try:
        ws.remove("nope")
        assert False
    except WalletError:
        pass

def test_ensure_seeded_from_file(tmp_path):
    from solders.keypair import Keypair

    kp = Keypair()
    f = Path(tmp_path) / "wallet.json"
    f.write_text(str(list(bytes(kp))))
    st = make_store(tmp_path)
    ws = WalletStore(st, "pw")
    seeded = ws.ensure_seeded_from_file(f, name="default")
    assert seeded is True
    assert ws.wallets() == ["default"]
    assert ws.active_name() == "default"
    assert ws.active_address() == str(kp.pubkey())
    # roundtrip works
    assert ws.active_keypair().pubkey() == kp.pubkey()


def test_seed_skipped_when_already_managed(tmp_path):
    from solders.keypair import Keypair

    f = Path(tmp_path) / "wallet.json"
    f.write_text(str(list(bytes(Keypair()))))
    st = make_store(tmp_path)
    ws = WalletStore(st, "pw")
    ws.add("main", Keypair())
    ws.set_active("main")
    assert ws.ensure_seeded_from_file(f, name="default") is False
    assert "default" not in ws.wallets()


def test_add_from_phantom_base58(tmp_path):
    import base58
    from solders.keypair import Keypair

    kp = Keypair()
    b58_secret = base58.b58encode(bytes(kp)).decode()  # 64-byte secret, Phantom style
    st = make_store(tmp_path)
    ws = WalletStore(st, "pw")
    loaded = ws.add_from_secret("phantom", b58_secret)
    assert loaded.pubkey() == kp.pubkey()
    ws.set_active("phantom")
    assert ws.active_keypair().pubkey() == kp.pubkey()


def test_add_from_json_array_still_works(tmp_path):
    from solders.keypair import Keypair

    kp = Keypair()
    st = make_store(tmp_path)
    ws = WalletStore(st, "pw")
    loaded = ws.add_from_secret("cli", str(list(bytes(kp))))
    assert loaded.pubkey() == kp.pubkey()


def test_add_from_seed_phrase(tmp_path):
    mn = ("abandon " * 11 + "about").strip()
    st = make_store(tmp_path)
    ws = WalletStore(st, "pw")
    kp = ws.add_from_seed_phrase("phrase", mn)
    assert kp.pubkey() == ws.keypair_from_seed_phrase(mn).pubkey()
    ws.set_active("phrase")
    assert ws.active_keypair().pubkey() == kp.pubkey()


def test_add_from_secret_auto_detects_seed(tmp_path):
    mn = ("abandon " * 11 + "about").strip()
    st = make_store(tmp_path)
    ws = WalletStore(st, "pw")
    kp = ws.add_from_secret("auto_seed", mn)
    assert kp.pubkey() == ws.keypair_from_seed_phrase(mn).pubkey()
    assert "auto_seed" in ws.wallets()

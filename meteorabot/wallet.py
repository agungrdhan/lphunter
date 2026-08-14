"""Wallet management: store multiple named wallets, track an active one, and
encrypt at-rest private keys.

A single active wallet is used for all reads (positions/PnL) and signing at any
moment. Adding/removing/replacing/switching is done via the store so the rest of
the bot can query the active wallet dynamically.
"""

from __future__ import annotations

import base64
import json
import logging

from cryptography.fernet import Fernet
from solders.keypair import Keypair
from solders.pubkey import Pubkey

from .store import Store

logger = logging.getLogger(__name__)

WALLETS_KEY = "wallets"
ACTIVE_KEY = "active_wallet"

DEFAULT_PASSPHRASE = "change-me-default"  # overridden at setup via env


class WalletError(Exception):
    pass


def _fernet(passphrase: str) -> Fernet:
    raw = passphrase.encode("utf-8")
    # Fernet needs a 32-byte urlsafe token; derive via SHA256.
    import hashlib

    key = base64.urlsafe_b64encode(hashlib.sha256(raw).digest())
    return Fernet(key)


class WalletStore:
    def __init__(self, store: Store, passphrase: str = ""):
        self._store = store
        self._pass = passphrase or DEFAULT_PASSPHRASE

    # ---- persistence helpers ----
    def _data(self) -> dict:
        return self._store.get(WALLETS_KEY, {}) or {}

    def _save(self, data: dict) -> None:
        self._store.set(WALLETS_KEY, data)

    def active_name(self) -> str | None:
        return self._store.get(ACTIVE_KEY) or None

    def set_active(self, name: str) -> None:
        if name not in self._data():
            raise WalletError(f"wallet '{name}' not found")
        self._store.set(ACTIVE_KEY, name)

    def _encrypt_secret(self, secret_bytes: bytes) -> str:
        return _fernet(self._pass).encrypt(secret_bytes).decode()

    def _decrypt_secret(self, token: str) -> bytes:
        try:
            return _fernet(self._pass).decrypt(token.encode())
        except Exception as exc:  # noqa: BLE001
            raise WalletError(f"could not decrypt wallet (wrong passphrase?): {exc}")

    # ---- list / get ----
    def wallets(self) -> list[str]:
        return sorted(self._data().keys())

    def address_of(self, name: str) -> str:
        w = self._data().get(name)
        if not w:
            raise WalletError(f"wallet '{name}' not found")
        return w.get("address", "")

    def active_address(self) -> str:
        name = self.active_name()
        if name:
            return self.address_of(name)
        return ""

    def keypair_of(self, name: str) -> Keypair:
        w = self._data().get(name)
        if not w:
            raise WalletError(f"wallet '{name}' not found")
        raw = self._decrypt_secret(w["secret"])
        return Keypair.from_bytes(raw)

    def active_keypair(self) -> Keypair:
        name = self.active_name()
        if not name:
            raise WalletError("no active wallet set")
        return self.keypair_of(name)

    # ---- mutate ----
    def add(self, name: str, keypair: Keypair) -> None:
        """Add (or replace) a wallet by keypair. Encrypts the secret at rest."""
        if not name or not name.strip():
            raise WalletError("wallet name cannot be empty")
        data = self._data()
        data[name.strip()] = {
            "address": str(keypair.pubkey()),
            "secret": self._encrypt_secret(bytes(keypair)),
        }
        self._save(data)

    def add_from_secret(self, name: str, secret: str | bytes) -> Keypair:
        """Add a wallet from a secret, accepting either:
          - a base58 private key (Phantom / Sollet "Private Key") OR
          - a keypair JSON array (Solana CLI / keypair.json, e.g. [196, ...]).
        """
        text = secret.decode() if isinstance(secret, bytes) else secret
        text = text.strip()
        # Try JSON array of u8 first (Solana CLI keypair).
        if text.startswith("["):
            try:
                arr = json.loads(text)
                keypair = Keypair.from_bytes(bytes(arr))
                self.add(name, keypair)
                return keypair
            except Exception as exc:  # noqa: BLE001
                raise WalletError(f"invalid keypair JSON array: {exc}")
        # Either a base58 private key or a BIP39 seed phrase (12/24 words).
        words = text.split()
        if 12 <= len(words) <= 24 and " " in text and not text.startswith("["):
            # looks like a seed phrase -> derive Phantom default account
            try:
                keypair = self.keypair_from_seed_phrase(text, account_index=0)
            except Exception as exc:  # noqa: BLE001
                raise WalletError(f"could not derive from seed phrase: {exc}") from exc
            self.add(name, keypair)
            return keypair
        try:
            keypair = Keypair.from_base58_string(text)
        except Exception as exc:  # noqa: BLE001
            raise WalletError(
                "Invalid input. You can paste a base58 PRIVATE KEY, a keypair.json "
                "array starting with '[', or a 12/24-word SEED PHRASE."
            ) from exc
        self.add(name, keypair)
        return keypair

    def keypair_from_seed_phrase(self, phrase: str, account_index: int = 0) -> Keypair:
        """Derive a Solana Keypair from a BIP39 seed phrase.

        Uses the standard Solana BIP44 path m/44'/501'/<account_index>'/0' — the
        same derivation Phantom uses for its default account (#0). This lets social
        login (Google/Apple) wallets, which only expose the seed phrase, be added.
        """
        try:
            from bip_utils import (
                Bip39SeedGenerator,
                Bip44,
                Bip44Coins,
                Bip44Changes,
            )
        except ImportError as exc:  # noqa: BLE001
            raise WalletError(
                "Seed-phrase support requires the 'bip_utils' package. Install it: "
                "pip install bip_utils"
            ) from exc

        phrase = " ".join(phrase.strip().split())
        try:
            seed = Bip39SeedGenerator(phrase).Generate()
            bip44 = Bip44.FromSeed(seed, Bip44Coins.SOLANA)
            acct = bip44.Purpose().Coin().Account(account_index)
            # Solana derivation: account / change 0 / index 0
            chain = acct.Change(Bip44Changes.CHAIN_EXT)
            priv = chain.AddressIndex(0).PrivateKey().Raw().ToBytes()
            # priv is the 32-byte Ed25519 seed; build the full 64-byte secret.
            return Keypair.from_seed(priv)
        except Exception as exc:  # noqa: BLE001
            raise WalletError(f"invalid seed phrase: {exc}") from exc

    def add_from_seed_phrase(self, name: str, phrase: str, account_index: int = 0) -> Keypair:
        kp = self.keypair_from_seed_phrase(phrase, account_index)
        self.add(name, kp)
        return kp

    def remove(self, name: str) -> None:
        data = self._data()
        if name not in data:
            raise WalletError(f"wallet '{name}' not found")
        del data[name]
        self._save(data)
        if self.active_name() == name:
            self._store.set(ACTIVE_KEY, None)

    def rename(self, old: str, new: str) -> None:
        data = self._data()
        if old not in data:
            raise WalletError(f"wallet '{old}' not found")
        if new in data and new != old:
            raise WalletError(f"wallet '{new}' already exists")
        data[new] = data.pop(old)
        self._save(data)
        if self.active_name() == old:
            self._store.set(ACTIVE_KEY, new)

    @staticmethod
    def from_wallet_file(path) -> Keypair:
        """Load a Keypair from a wallet.json (array of secret bytes)."""
        raw = json.loads(path.read_text())
        return Keypair.from_bytes(bytes(raw))

    def ensure_seeded_from_file(self, path, name: str = "default") -> bool:
        """Import the legacy wallet.json into the managed list at startup.

        Registers it as `name` and activates it, but only if there are no managed
        wallets yet and the file exists. Returns True if it seeded/activated.

        (Encrypts at rest, so the secret is no longer stored in plaintext.)
        """
        from pathlib import Path

        p = Path(path)
        if not p.exists():
            return False
        if self._data() and self.active_name():
            return False  # already have managed wallets
        try:
            kp = self.from_wallet_file(p)
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not import wallet.json: %s", exc)
            return False
        if name not in self._data():
            self.add(name, kp)
        if self.active_name() is None:
            self.set_active(name)
        logger.info("seeded legacy wallet.json as managed wallet '%s' (%s)", name, kp.pubkey())
        return True

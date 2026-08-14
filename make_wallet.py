import json
import sys
from pathlib import Path

from solders.keypair import Keypair


def main() -> None:
    if not sys.stdin.isatty():
        secret = sys.stdin.read().strip()
    else:
        secret = input("Paste your Solana base58 private key, then press Enter: ").strip()
    if not secret:
        print("No key provided. Aborting.")
        sys.exit(1)

    try:
        kp = Keypair.from_base58_string(secret)
    except Exception as exc:
        print("Could not parse the key:", exc)
        sys.exit(1)

    raw = list(bytes(kp))
    if len(raw) != 64:
        print(f"Unexpected length {len(raw)} (expected 64). Aborting.")
        sys.exit(1)

    out = Path(__file__).resolve().parent / "wallet.json"
    out.write_text(json.dumps(raw))
    print(f"Saved keypair for {kp.pubkey()} to {out}")
    print(f"Verify this matches your OKX wallet address: {kp.pubkey()}")


if __name__ == "__main__":
    main()
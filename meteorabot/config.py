from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


@dataclass
class Settings:
    telegram_bot_token: str = field(
        default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "")
    )
    telegram_chat_id: str = field(
        default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", "")
    )
    wallet_address: str = field(
        default_factory=lambda: os.getenv("WALLET_ADDRESS", "")
    )
    wallet_passphrase: str = field(
        default_factory=lambda: os.getenv("WALLET_PASSPHRASE", "change-me-default")
    )
    solana_rpc_url: str = field(
        default_factory=lambda: os.getenv(
            "SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com"
        )
    )
    auto_zap_dry_run: bool = field(
        default_factory=lambda: os.getenv("AUTO_ZAP_DRY_RUN", "true").lower()
        == "true"
    )
    scan_interval_sec: int = field(
        default_factory=lambda: int(os.getenv("SCAN_INTERVAL_SEC", "300"))
    )
    fast_price_interval_sec: int = field(
        default_factory=lambda: int(os.getenv("FAST_PRICE_INTERVAL_SEC", "3"))
    )
    zap_out_target_mint: str = field(
        default_factory=lambda: os.getenv(
            "ZAP_OUT_TARGET_MINT", "So11111111111111111111111111111111111111112"
        )
    )
    data_api_base: str = field(
        default_factory=lambda: os.getenv(
            "DATA_API_BASE", "https://dlmm.datapi.meteora.ag"
        )
    )
    jupiter_quote_url: str = field(
        default_factory=lambda: os.getenv(
            "JUPITER_QUOTE_URL", "https://api.jup.ag/swap/v1"
        )
    )
    gmgn_api_base: str = field(
        default_factory=lambda: os.getenv(
            "GMGN_API_BASE", "https://openapi.gmgn.ai"
        )
    )
    gmgn_api_key: str = field(
        default_factory=lambda: os.getenv("GMGN_API_KEY", "")
    )
    rug_alert_enabled: bool = field(
        default_factory=lambda: os.getenv("RUG_ALERT_ENABLED", "true").lower()
        == "true"
    )
    rug_check_interval_sec: int = field(
        default_factory=lambda: int(os.getenv("RUG_CHECK_INTERVAL_SEC", "300"))
    )
    rug_score_threshold: int = field(
        default_factory=lambda: int(os.getenv("RUG_SCORE_THRESHOLD", "35"))
    )
    rug_holders_drop_pct: float = field(
        default_factory=lambda: float(os.getenv("RUG_HOLDERS_DROP_PCT", "20"))
    )
    automation_enabled: bool = field(
        default_factory=lambda: os.getenv("AUTOMATION_ENABLED", "true").lower()
        == "true"
    )
    automation_interval_sec: int = field(
        default_factory=lambda: int(os.getenv("AUTOMATION_INTERVAL_SEC", "120"))
    )
    reconcile_interval_sec: int = field(
        default_factory=lambda: int(os.getenv("RECONCILE_INTERVAL_SEC", "120"))
    )
    reconcile_enabled: bool = field(
        default_factory=lambda: os.getenv("RECONCILE_ENABLED", "true").lower()
        == "true"
    )
    watcher_enabled: bool = field(
        default_factory=lambda: os.getenv("WATCHER_ENABLED", "true").lower()
        == "true"
    )
    watcher_interval_sec: int = field(
        default_factory=lambda: int(os.getenv("WATCHER_INTERVAL_SEC", "180"))
    )
    close_detect_grace_sec: int = field(
        default_factory=lambda: int(os.getenv("CLOSE_DETECT_GRACE_SEC", "120"))
    )
    sniper_enabled: bool = field(
        default_factory=lambda: os.getenv("SNIPER_ENABLED", "false").lower()
        == "true"
    )
    sniper_target_wallet: str = field(
        default_factory=lambda: os.getenv("SNIPER_TARGET_WALLET", "")
    )
    sniper_mode: str = field(
        default_factory=lambda: os.getenv("SNIPER_MODE", "manual").lower()
    )
    sniper_buy_sol: float = field(
        default_factory=lambda: float(os.getenv("SNIPER_BUY_SOL", "0.2"))
    )
    sniper_hold_sec: int = field(
        default_factory=lambda: int(os.getenv("SNIPER_HOLD_SEC", "7"))
    )
    sniper_tp_pct: float = field(
        default_factory=lambda: float(os.getenv("SNIPER_TP_PCT", "15"))
    )
    sniper_sl_pct: float = field(
        default_factory=lambda: float(os.getenv("SNIPER_SL_PCT", "10"))
    )
    sniper_poll_sec: int = field(
        default_factory=lambda: int(os.getenv("SNIPER_POLL_SEC", "2"))
    )
    pnl_enabled: bool = field(
        default_factory=lambda: os.getenv("PNL_ENABLED", "true").lower()
        == "true"
    )
    auto_farm_mc_min: float = field(
        default_factory=lambda: float(os.getenv("AUTO_FARM_MC_MIN", "150000"))
    )
    auto_farm_fee_sol_min: float = field(
        default_factory=lambda: float(os.getenv("AUTO_FARM_FEE_SOL_MIN", "25"))
    )
    best_pools_gmgn_vol_min: float = field(
        default_factory=lambda: float(os.getenv("BEST_POOLS_GMGN_VOL_MIN", "30000"))
    )
    auto_farm_vol_min: float = field(
        default_factory=lambda: float(os.getenv("AUTO_FARM_VOL_MIN", "2.5"))
    )
    pool_bin_min: int = field(
        default_factory=lambda: int(os.getenv("POOL_BIN_MIN", "80"))
    )
    pool_bin_max: int = field(
        default_factory=lambda: int(os.getenv("POOL_BIN_MAX", "125"))
    )
    feeds_vol_min: float = field(
        default_factory=lambda: float(os.getenv("FEEDS_VOL_MIN", "2.5"))
    )
    sl_confirm_scans: int = field(
        default_factory=lambda: int(os.getenv("SL_CONFIRM_SCANS", "3"))
    )
    sl_confirm_window_sec: int = field(
        default_factory=lambda: int(os.getenv("SL_CONFIRM_WINDOW_SEC", "45"))
    )
    discovery_enabled: bool = field(
        default_factory=lambda: os.getenv("DISCOVERY_ENABLED", "true").lower()
        == "true"
    )
    discovery_interval_sec: int = field(
        default_factory=lambda: int(os.getenv("DISCOVERY_INTERVAL_SEC", "300"))
    )
    volume_avg_per_min: float = field(
        default_factory=lambda: float(os.getenv("VOLUME_AVG_PER_MIN", "500"))
    )
    volume_alert_top_n: int = field(
        default_factory=lambda: int(os.getenv("VOLUME_ALERT_TOP_N", "5"))
    )
    volume_alert_cooldown_minutes: int = field(
        default_factory=lambda: int(os.getenv("VOLUME_ALERT_COOLDOWN_MINUTES", "5"))
    )
    volume_gmgn_5m_min: float = field(
        default_factory=lambda: float(os.getenv("VOLUME_GMGN_5M_MIN", "75000"))
    )
    exclude_token_mints: tuple = field(
        default_factory=lambda: tuple(
            m.strip()
            for m in os.getenv("EXCLUDE_TOKEN_MINTS", "").split(",")
            if m.strip()
        )
    )
    new_pool_tvl_threshold: float = field(
        default_factory=lambda: float(os.getenv("NEW_POOL_TVL_THRESHOLD", "10000"))
    )
    new_pool_fresh_minutes: int = field(
        default_factory=lambda: int(os.getenv("NEW_POOL_FRESH_MINUTES", "120"))
    )
    rebalance_up_pct: float = field(
        default_factory=lambda: float(os.getenv("REBALANCE_UP_PCT", "10"))
    )
    rebalance_cooldown_min: int = field(
        default_factory=lambda: int(os.getenv("REBALANCE_COOLDOWN_MIN", "60"))
    )
    rebalance_reopen: bool = field(
        default_factory=lambda: os.getenv("REBALANCE_REOPEN", "false").lower()
        == "true"
    )
    oor_exit_enabled: bool = field(
        default_factory=lambda: os.getenv("OOR_EXIT_ENABLED", "true").lower()
        == "true"
    )
    oor_exit_min_sec: int = field(
        default_factory=lambda: int(os.getenv("OOR_EXIT_MIN_SEC", "300"))
    )
    oor_exit_vol_max: float = field(
        default_factory=lambda: float(os.getenv("OOR_EXIT_VOL_MAX", "0.5"))
    )
    reopen_skip_dead_coin: bool = field(
        default_factory=lambda: os.getenv("REOPEN_SKIP_DEAD_COIN", "true").lower()
        == "true"
    )
    dry_run: bool = field(default=True)

    @property
    def volume_5m_threshold(self) -> float:
        return self.volume_avg_per_min * 5

    @property
    def state_file(self) -> Path:
        return BASE_DIR / "state.json"

    @property
    def api_key_path(self) -> Path:
        return BASE_DIR / ".api_payer"

    @property
    def keypair_path(self) -> Path:
        return BASE_DIR / "wallet.json"

    @property
    def refresh_interval_sec(self) -> int:
        return self.scan_interval_sec


def load_settings() -> Settings:
    return Settings()
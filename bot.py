from __future__ import annotations

import asyncio
import fcntl
import logging
import sys
from pathlib import Path

from telegram.ext import Application

from meteorabot.api import build_client
from meteorabot.autofarm import AutoFarm
from meteorabot.bot_handlers import BotApp
from meteorabot.config import load_settings
from meteorabot.discovery import DiscoveryScanner
from meteorabot.gmgn import GmgnClient
from meteorabot.monitor import Monitor
from meteorabot.pnl import PnlTracker
from meteorabot.reconciler import Reconciler
from meteorabot.rug import RugGuard
from meteorabot.sniper import CreatorSniper
from meteorabot.watcher import PositionWatcher
from meteorabot.store import Store
from meteorabot.zapper import ZapOutExecutor

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("bot")


def _acquire_lock() -> Path | None:
    lock_path = Path(__file__).resolve().with_name(".bot.lock")
    with lock_path.open("w") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None
        return lock_file


def main() -> None:
    lock_file = _acquire_lock()
    if lock_file is None:
        print(
            "ERROR: another instance of this bot is already running "
            "(see .bot.lock). Telegram only allows one getUpdates poller per bot token.",
            file=sys.stderr,
        )
        sys.exit(1)

    settings = load_settings()

    api = build_client(settings.data_api_base)
    store = Store(settings.state_file)

    from meteorabot.wallet import WalletStore

    wallet_store = WalletStore(store, settings.wallet_passphrase)

    from meteorabot.ai_learning import AILearningEngine

    ai_engine = AILearningEngine(store)
    # Auto-import the legacy wallet.json (e.g. your OKX wallet) into the managed
    # list at startup so it shows up in the Wallet Manager.
    wallet_store.ensure_seeded_from_file(settings.keypair_path, name="default")
    # If the user has set an active managed wallet, use it as the live address
    # for all reads/signing (single-active-wallet model).
    active_addr = wallet_store.active_address()
    if active_addr:
        settings.wallet_address = active_addr

    bot_app = BotApp(settings=settings, api=api, store=store, monitor=None, executor=None)
    application = bot_app.build_application()

    async def start_monitor(app: Application) -> None:
        executor = ZapOutExecutor(settings, wallet_store=wallet_store)
        bot_app.executor = executor
        bot_app.wallet_store = wallet_store
        mt = Monitor(api, store, settings, bot_app.notify, zap_executor=executor)
        mt.ai = ai_engine
        bot_app.monitor = mt
        app.bot_data["monitor_task"] = asyncio.get_running_loop().create_task(
            mt.run_forever()
        )
        if settings.discovery_enabled:
            scout = DiscoveryScanner(
                settings,
                store,
                bot_app.notify,
                gmgn=GmgnClient(settings.gmgn_api_base, settings.gmgn_api_key),
            )
            bot_app.scout = scout
            app.bot_data["discovery_task"] = asyncio.get_running_loop().create_task(
                scout.run_forever()
            )
        if settings.rug_alert_enabled:
            rug = RugGuard(
                settings,
                store,
                api,
                GmgnClient(settings.gmgn_api_base, settings.gmgn_api_key),
                bot_app.notify,
            )
            bot_app.rug = rug
            app.bot_data["rug_task"] = asyncio.get_running_loop().create_task(
                rug.run_forever()
            )
        if settings.automation_enabled:
            farm = AutoFarm(
                settings,
                store,
                api,
                executor,
                GmgnClient(settings.gmgn_api_base, settings.gmgn_api_key),
                bot_app.notify,
            )
            farm.ai = ai_engine
            bot_app.autofarm = farm
            app.bot_data["automation_task"] = asyncio.get_running_loop().create_task(
                farm.run_forever()
            )
        if settings.pnl_enabled:
            pnl_t = PnlTracker(settings, store, api, bot_app.notify)
            bot_app.pnl = pnl_t
            app.bot_data["pnl_task"] = asyncio.get_running_loop().create_task(
                pnl_t.run_forever()
            )
        if settings.reconcile_enabled:
            recon = Reconciler(settings, store, api, bot_app.notify)
            bot_app.reconciler = recon
            app.bot_data["recon_task"] = asyncio.get_running_loop().create_task(
                recon.run_forever()
            )
        if settings.watcher_enabled:
            watcher = PositionWatcher(settings, store, api, executor, bot_app.notify)
            bot_app.watcher = watcher
            app.bot_data["watcher_task"] = asyncio.get_running_loop().create_task(
                watcher.run_forever()
            )
        if settings.sniper_enabled and settings.sniper_target_wallet:
            sniper = CreatorSniper(
                settings, store, bot_app.notify, executor=executor
            )
            bot_app.sniper = sniper
            app.bot_data["sniper_task"] = asyncio.get_running_loop().create_task(
                sniper.run_forever()
            )

    async def stop_monitor(app: Application) -> None:
        task = app.bot_data.get("monitor_task")
        if task is not None:
            task.cancel()
        dtask = app.bot_data.get("discovery_task")
        if dtask is not None:
            dtask.cancel()
        rtask = app.bot_data.get("rug_task")
        if rtask is not None:
            rtask.cancel()
        ftask = app.bot_data.get("automation_task")
        if ftask is not None:
            ftask.cancel()
        ptask = app.bot_data.get("pnl_task")
        if ptask is not None:
            ptask.cancel()
        rtask2 = app.bot_data.get("recon_task")
        if rtask2 is not None:
            rtask2.cancel()
        wtask = app.bot_data.get("watcher_task")
        if wtask is not None:
            wtask.cancel()
        stask = app.bot_data.get("sniper_task")
        if stask is not None:
            stask.cancel()
        if bot_app.monitor is not None:
            bot_app.monitor.request_stop()
        if getattr(bot_app, "scout", None) is not None:
            await bot_app.scout.aclose()
        if getattr(bot_app, "rug", None) is not None:
            await bot_app.rug.aclose()
        if getattr(bot_app, "autofarm", None) is not None:
            await bot_app.autofarm.aclose()
        if bot_app.executor is not None:
            await bot_app.executor.aclose()
        await api.aclose()

    application.post_init = start_monitor
    application.post_shutdown = stop_monitor

    try:
        application.run_polling(drop_pending_updates=True)
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
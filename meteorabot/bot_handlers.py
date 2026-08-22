from __future__ import annotations

import asyncio
import logging
import re
import inspect

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from solders.pubkey import Pubkey

from .api import MeteoraAPI
from .config import Settings
from .discovery import is_sol_meme_pool, swing_percent
from .gmgn import GmgnClient
from .formatting import (
    DIVIDER,
    format_position,
    format_portfolio_summary,
    fmt_pct,
    fmt_price,
    fmt_usd,
    html_bold,
    html_esc,
    progress_bar,
    token_name,
)
from .monitor import (
    Monitor,
    REBALANCE_KEY,
    REBAL_FIRED_AT_KEY,
    REF_KEY,
    SL_EDGE_KEY,
    TP_KEY,
    SL_KEY,
    USER_CLOSED_KEY,
    USED_KEY,
)
from .store import Store
from .zapper import ZapOutExecutor

logger = logging.getLogger(__name__)

ALLOWED = "allowed"

HOME_TEXT = "🏠 Main Menu\n\nPick an option below:"

_MENU_BUTTONS = [
    ["🏆 Best Pools", "🧪 Fresh Pools"],
    ["📊 Positions", "📅 PNL"],
    ["🤖 Auto-Farm", "📋 Status"],
    ["⚙️ Settings"],
]

_MENU_HANDLERS = {
    "positions": "cmd_positions",
    "status": "cmd_status",
    "tpsl": "cmd_tpsl",
    "best pools": "cmd_best",
    "fresh pools": "cmd_fresh",
    "autofarm": "cmd_autofarm",
    "pnl": "cmd_pnl",
    "settings": "cmd_settings",
}

TP_OPTIONS = (2, 5, 10, 15)
SL_OPTIONS = (5, 10, 15)
SL_PRICE_OPTIONS = (5, 10, 15, 20)


def _normalize(text: str) -> str:
    return re.sub(r"[^\w\s]", "", text).lower().strip()


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=data)


def _url_btn(text: str, url: str) -> InlineKeyboardButton:
    """A clickable button that opens an external URL (works on mobile + desktop)."""
    return InlineKeyboardButton(text, url=url)


def _meteora_pool_url(pool_address: str) -> str:
    """Deep-link into the Meteora DLMM app for a position in a pool.

    The DLMM route segment is the POOL address (not the per-position account),
    with referrer=portfolio — the URL Meteora generates from its portfolio page.
    """
    return f"https://app.meteora.ag/dlmm/{pool_address}?referrer=portfolio"


def vol_tag(v: float) -> str:
    if v >= 20:
        return f"🚀 {v:.1f}%"
    if v >= 10:
        return f"🔥 {v:.1f}%"
    if v >= 5:
        return f"⚡ {v:.1f}%"
    return f"↕️ {v:.1f}%"


def _pool_tag(p: dict) -> str:
    """Short differentiator for a pool button: base fee + bin step."""
    name = p.get("name") or (p.get("token_x") or {}).get("symbol") or "?"
    pc = p.get("pool_config") or {}
    bits = [name]
    fee = pc.get("base_fee_pct")
    if fee is not None:
        try:
            bits.append(f"{float(fee):g}% fee")
        except (TypeError, ValueError):
            pass
    step = pc.get("bin_step")
    if step:
        bits.append(f"step {step}")
    return " · ".join(bits)


class BotApp:
    def __init__(
        self,
        settings: Settings,
        api: MeteoraAPI,
        store: Store,
        monitor: Monitor,
        executor: ZapOutExecutor,
    ):
        self.settings = settings
        self.api = api
        self.store = store
        self.monitor = monitor
        self.executor = executor
        self.wallet_store = getattr(self, "wallet_store", None)
        self._wallet_pending: dict | None = None
        self.gmgn = GmgnClient(settings.gmgn_api_base, settings.gmgn_api_key)

    def apply_active_wallet(self) -> str | None:
        """Point the whole bot at the active managed wallet (reads + signing)."""
        if not self.wallet_store:
            return None
        addr = self.wallet_store.active_address()
        if addr:
            self.settings.wallet_address = addr
        if self.executor is not None:
            self.executor.reset_keypair()
        return addr

    def _excluded(self) -> frozenset:
        return frozenset(self.settings.exclude_token_mints or ())

    @property
    def token(self) -> str:
        if not self.settings.telegram_bot_token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")
        return self.settings.telegram_bot_token

    def _is_allowed(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
        if not self.settings.telegram_chat_id:
            return False
        allowed = int(self.settings.telegram_chat_id) == update.effective_user.id
        if not allowed:
            logger.warning("blocked message from user %s", update.effective_user.id)
        return allowed

    def _menu_keyboard(self) -> ReplyKeyboardMarkup:
        return ReplyKeyboardMarkup(
            [list(row) for row in _MENU_BUTTONS],
            resize_keyboard=True,
            input_field_placeholder="Pick an option below…",
        )

    def _home_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [_btn("🏆 Best Pools", "nav:best"), _btn("🧪 Fresh Pools", "nav:fresh")],
                [_btn("📊 Positions", "nav:positions"), _btn("📅 PNL", "nav:pnl")],
                [_btn("🤖 Auto-Farm", "nav:autofarm"), _btn("📋 Status", "nav:status")],
                [_btn("🎯 Sniper", "nav:sniper"), _btn("⚙️ Settings", "nav:settings")],
            ]
        )

    async def _settings_menu(self, query, action: str) -> None:
        # action = "settings" (main) or "settings:wallet", "settings:wallet:switch:<name>" ...
        parts = action.split(":")
        sub = parts[1] if len(parts) > 1 else ""
        if sub == "wallet":
            await self._wallet_menu(query)
            return
        eng = bool(self._engine_enabled())
        eng_btn = "🔴 Shutdown Engine" if eng else "🟢 Start Engine"
        ai = bool(self.store and self.store.get("ai_learning_enabled", False))
        ai_btn = "🧠 AI Learning: ON" if ai else "🧠 AI Learning: OFF"
        rows = [
            [_btn("👛 Wallet", "nav:settings:wallet")],
            [_btn(eng_btn, "engine:toggle")],
            [_btn(ai_btn, "ai:toggle")],
            [_btn("🔙 Back", "nav:home")],
        ]
        status = ("ENGINE: <b>ON</b> 🟢 — autonomous op running"
                  if eng else "ENGINE: <b>OFF</b> 🔴 — autonomous op paused")
        ai_status = ("🧠 AI Learning: <b>ON</b> — learned EV gating active"
                     if ai else "🧠 AI Learning: <b>OFF</b> (default)")
        await self._emit(
            query,
            html_bold("⚙️ Settings") + f"\n{status}\n{ai_status}\n\nChoose a category:",
            InlineKeyboardMarkup(rows),
            parse_mode="HTML",
        )

    def _engine_enabled(self) -> bool:
        return bool(self.store and (self.store.get("engine_enabled", True)))

    async def _engine_toggle(self, query) -> None:
        eng = self._engine_enabled()
        new_val = not eng
        self.store.set("engine_enabled", new_val)
        state_txt = (
            "✅ Engine <b>STARTED</b> — autonomous operations resumed (auto-farm, TP/SL, rebalance, watcher)."
            if new_val
            else "⏹ Engine <b>SHUT DOWN</b> — autonomous operations paused."
        )
        if not new_val:
            state_txt += (
                "\n\nℹ️ Your existing positions are untouched (not auto-closed). "
                "Auto-farm, TP/SL/rebalance, watcher and the self-diagnosis engine "
                "will not run until you START the engine again."
            )
        await self._emit(query, state_txt, self._back_keyboard([_btn("⚙️ Back to Settings", "nav:settings")]), parse_mode="HTML")

    async def _ai_toggle(self, query) -> None:
        from .ai_learning import AILearningEngine

        ai = AILearningEngine(self.store)
        new_val = not ai.enabled()
        ai.set_enabled(new_val)
        model = ai.model()
        total = sum(m.get("trades", 0) for m in model.get("mints", {}).values())
        if new_val:
            txt = (
                html_bold("🧠 AI Learning: ON")
                + f"\n\nLearned outcomes so far: <b>{total}</b> trades across "
                f"<b>{len(model.get('mints', {}))}</b> tokens.\n"
                "Auto-farm will now skip candidate coins whose profile has "
                "historically been unprofitable (learned EV gating).\n"
                "It keeps learning from each closed position as you trade."
            )
        else:
            txt = (
                html_bold("🧠 AI Learning: OFF")
                + "\n\nAuto-farm uses the original rule-based gating only. "
                "Your learned model is preserved and will resume when you turn it back on."
            )
        await self._emit(query, txt, self._back_keyboard([_btn("⚙️ Back to Settings", "nav:settings")]), parse_mode="HTML")

    async def _wallet_balance_usd(self, address: str) -> "float | None":
        """SOL balance in USD for an arbitrary wallet address (best-effort)."""
        try:
            from solana.rpc.async_api import AsyncClient

            async with AsyncClient(self.settings.solana_rpc_url) as client:
                lamports = (
                    await client.get_balance(Pubkey.from_string(address))
                ).value
            sol = lamports / 1e9
        except Exception as exc:
            logger.warning("wallet balance fetch failed for %s: %s", address, exc)
            return None
        price = await self._sol_price_usd()
        if price is None:
            return None
        return sol * price

    async def _sol_price_usd(self) -> "float | None":
        """Best-effort SOL/USD price, tried from multiple sources and cached."""
        import time as _t

        now = _t.time()
        cached = getattr(self, "_sol_price_cache", None)
        if cached and now - cached[0] < 120:  # reuse for up to 2 min
            return cached[1]
        sources = [
            lambda h: h.get(
                "https://price.jup.ag/v6/price",
                params={"ids": "So11111111111111111111111111111111111111112"},
            ),
            lambda h: h.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={"ids": "solana", "vs_currencies": "usd"},
            ),
        ]
        import httpx

        price = None
        async with httpx.AsyncClient(timeout=8) as http:
            for fn in sources:
                try:
                    resp = await fn(http)
                    data = resp.json()
                    if "data" in data:
                        sol = data["data"]["So11111111111111111111111111111111111111112"]
                        price = float(sol["price"])
                    else:
                        price = float(data["solana"]["usd"])
                    break
                except Exception as exc:  # noqa: BLE001
                    logger.warning("sol price source failed: %s", exc)
        if price is not None:
            self._sol_price_cache = (int(now), price)
        return price

    async def _wallet_menu(self, query) -> None:
        from .wallet import WalletError

        ws = self.wallet_store
        lines = [html_bold("👛 Wallet Manager")]
        if ws is None:
            await self._emit(
                query,
                "Wallet store not initialized.",
                self._back_keyboard([_btn("➕ Add Wallet", "wadd:start")]),
                parse_mode="HTML",
            )
            return
        active = ws.active_name()
        wallets = ws.wallets()
        if not wallets:
            lines.append("No managed wallets yet.")
        else:
            lines.append("")
            for name in wallets:
                mark = "🟢" if name == active else "⚪"
                addr = ws.address_of(name)
                bal = await self._wallet_balance_usd(addr)
                bal_txt = f" · ${bal:,.2f}" if bal is not None else " · —"
                lines.append(f"{mark} {name} — `{addr[:10]}…`{bal_txt}")
        lines.append("")
        lines.append("Customize with the buttons below (add by pasting a secret key / seed phrase).")
        rows = []
        for name in wallets:
            if name != active:
                rows.append([_btn(f"🔄 Switch → {name}", f"wswitch:{name}")])
            rows.append([
                _btn(f"✏️ Edit — {name}", f"wren:{name}"),
                _btn(f"🗑 Delete — {name}", f"wdel:{name}"),
            ])
        rows.append([_btn("➕ Add Wallet", "wadd:start")])
        rows.append([_btn("🔙 Back", "nav:settings")])
        await self._emit(query, "\n".join(lines), InlineKeyboardMarkup(rows), parse_mode="HTML")

    async def _wallet_switch(self, query, name: str) -> None:
        from .wallet import WalletError

        try:
            self.wallet_store.set_active(name)
            self.apply_active_wallet()
            await self._wallet_menu(query)
        except WalletError as exc:
            await self._emit(query, f"❌ {exc}", self._back_keyboard())

    async def _wallet_remove(self, query, name: str) -> None:
        from .wallet import WalletError

        try:
            self.wallet_store.remove(name)
            self.apply_active_wallet()
            await self._wallet_menu(query)
        except WalletError as exc:
            await self._emit(query, f"❌ {exc}", self._back_keyboard())

    async def _wallet_rename(self, query, name: str) -> None:
        # Ask for the new name via text input.
        context = query.message.chat  # not used for storing; use query's context
        # We store the intent on the query proxy's chat in user_data indirectly
        # via a class-level pending map on self to avoid context plumbing.
        self._wallet_pending = {"op": "rename", "name": name}
        await self._emit(
            query,
            f"✏️ Reply with a new name for wallet <b>{name}</b>:",
            self._back_keyboard(),
            parse_mode="HTML",
        )

    async def _wallet_add_start(self, query) -> None:
        self._wallet_pending = {"op": "add_name"}
        await self._emit(
            query,
            html_bold("➕ Add Wallet") + "\n\nStep 1/2 — reply with a name for this wallet "
            "(e.g. <code>main</code>):",
            self._back_keyboard(),
            parse_mode="HTML",
        )
    def _handle_wallet_text(self, update, context, text: str) -> bool:
        """Handle text input for wallet add/rename flows. Returns True if consumed."""
        pending = getattr(self, "_wallet_pending", None)
        if not pending:
            return False
        from .wallet import WalletError

        op = pending.get("op")
        try:
            if op == "add_name":
                self._wallet_pending = {"op": "add_secret", "name": text.strip()}
                asyncio.ensure_future(self._reply_and_ask(
                    update, context,
                    html_bold("Step 2/2") + "\n\nNow paste your SECRET. Any of these works:\n"
                    "• <b>Phantom Private Key</b> (base58 string), or\n"
                    "• <b>Seed phrase</b> (12/24 words — for Google/Apple login wallets), or\n"
                    "• <b>keypair.json</b> array starting with <code>[</code>.",
                ))
                return True
            if op == "add_secret":
                name = pending.get("name", "wallet")
                kp = self.wallet_store.add_from_secret(name, text.strip())
                self._wallet_pending = None
                self.wallet_store.set_active(name)
                self.apply_active_wallet()
                text2 = (
                    f"{html_bold('✅ Wallet added & active')}\n"
                    f"• Name: <b>{name}</b>\n"
                    f"• Address: <code>{kp.pubkey()}</code>"
                )
                asyncio.ensure_future(self._reply_and_back(update, context, text2, "nav:settings:wallet"))
                return True
            if op == "rename":
                new = text.strip()
                self.wallet_store.rename(pending["name"], new)
                self._wallet_pending = None
                self.apply_active_wallet()
                asyncio.ensure_future(self._reply_and_back(
                    update, context,
                    f"{html_bold('✅ Renamed')} to <b>{new}</b>",
                    "nav:settings:wallet",
                ))
                return True
        except WalletError as exc:
            self._wallet_pending = None
            asyncio.ensure_future(self._reply_and_back(
                update, context, f"❌ {exc}", "nav:settings:wallet"
            ))
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("wallet text flow error: %s", exc)
            self._wallet_pending = None
            asyncio.ensure_future(self._reply_and_back(
                update, context, f"❌ Could not process: {exc}", "nav:settings:wallet"
            ))
            return True
        return False

    async def _reply_and_ask(self, update, context, text: str) -> None:
        try:
            await update.message.reply_text(text, parse_mode="HTML")
        except Exception:
            pass

    async def _reply_and_back(self, update, context, text: str, nav: str) -> None:
        from telegram import InlineKeyboardMarkup

        rows = InlineKeyboardMarkup([[_btn("🔙 Back", nav)]])
        try:
            await update.message.reply_text(text, reply_markup=rows, parse_mode="HTML")
        except Exception:
            pass

    def _back_keyboard(self, extra: list[InlineKeyboardButton] | None = None) -> InlineKeyboardMarkup:
        row = (extra or []) + [_btn("🔙 Back", "nav:home")]
        return InlineKeyboardMarkup([row])

    def _report_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [_btn("🔄 Refresh prices", "refresh")],
                [_btn("🔙 Back", "nav:home")],
            ]
        )

    async def _emit(self, target, text: str, reply_markup=None, parse_mode=None) -> None:
        # CallbackQuery -> edit the tapped message; Message -> reply with a new one.
        if hasattr(target, "message"):
            try:
                await target.edit_message_text(
                    text, reply_markup=reply_markup, parse_mode=parse_mode
                )
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            await target.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        except Exception as exc:
            logger.warning("emit failed: %s", exc)

    async def notify(self, monitor, event: str, payload: dict) -> None:
        app: Application = self._app
        chat_id = int(self.settings.telegram_chat_id)
        try:
            if event == "zap":
                pos = payload["position"]
                reason = payload.get("reason", "TP/SL")
                dry_run = bool(payload.get("dry_run", self.settings.auto_zap_dry_run))
                pair = f"{token_name(pos.token_x)}/{token_name(pos.token_y)}"
                st = self.store.positions_state().get(pos.position_address) or {}
                pnl_txt = fmt_pct(pos.pnl_pct)
                if reason == "TP":
                    headline = html_bold(f"🚨 TP TRIGGER — {pair}")
                    detail = (
                        f"PnL reached {pnl_txt} against target +{st.get(TP_KEY, '')}%."
                    )
                elif reason == "SL_PRICE":
                    headline = html_bold(f"🚨 PRICE SL TRIGGER — {pair}")
                    detail = (
                        f"Price fell more than {float(st.get(SL_EDGE_KEY, 0) or 0):.0f}% "
                        f"below your range edge (now {fmt_price(pos.pool_active_price)})."
                    )
                elif reason == "REBALANCE":
                    headline = html_bold(f"🔁 AUTO REBALANCE — {pair}")
                    detail = (
                        f"Price moved >{self.settings.rebalance_up_pct:.0f}% above your range "
                        f"(now {fmt_price(pos.pool_active_price)}). Closing to SOL and reopening "
                        "the same size & composition."
                    )
                else:  # SL (PnL)
                    headline = html_bold(f"🚨 SL TRIGGER — {pair}")
                    detail = (
                        f"PnL fell to {pnl_txt} against target -{st.get(SL_KEY, '')}%."
                    )
                text = headline + "\n" + detail + "\n"
                if dry_run:
                    text += ("🛟 Dry-run: tap to zap out manually. "
                             "Auto-execution is OFF until AUTO_ZAP_DRY_RUN=false.")
                    keyboard = self._back_keyboard(
                        [_btn("⚡ Zap out now", f"zapout:{pos.position_address}")]
                    )
                else:
                    text += "⚙️ Auto zap-out 100% → SOL executing now…"
                    keyboard = self._back_keyboard()
                await app.bot.send_message(
                    chat_id, text, reply_markup=keyboard, parse_mode="HTML"
                )
            elif event == "zap_result":
                pos = payload["position"]
                pair = f"{token_name(pos.token_x)}/{token_name(pos.token_y)}"
                reopened = payload.get("reopened") or False
                reopened_addrs = payload.get("reopened_positions") or []
                if payload.get("ok"):
                    f = payload.get("facts") or {}
                    # Message 1 — the zap-out report (preserved as-is).
                    zap_text = [
                        self._zap_report_html(f),
                        "",
                        html_bold("✅ Auto zap-out completed")
                        + f"\n{pair}: exited to SOL.",
                    ]
                    await app.bot.send_message(
                        chat_id, "\n".join(zap_text), parse_mode="HTML"
                    )
                    # Message 2 — separate rebalance confirmation bubble. Only sent
                    # once the new position is genuinely confirmed on-chain and
                    # settled/visible in Meteora. If not yet, we send nothing rather
                    # than a misleading placeholder (must match reality).
                    if payload.get("reason") == "REBALANCE" and reopened and reopened_addrs:
                        card = await self._reopened_position_card(
                            pos, reopened_addrs, timeout_sec=20
                        )
                        if card:
                            await app.bot.send_message(
                                chat_id, card, parse_mode="HTML"
                            )
                else:
                    if payload.get("skipped_rebalance"):
                        text = (
                            html_bold("⚠️ Auto rebalance skipped")
                            + f"\n{pair}: {html_esc(payload.get('error') or 'unknown reason')}."
                            + "\nNothing was closed — position & capital kept as-is."
                            + "\nTo enable auto-rebalance set REBALANCE_REOPEN=true in .env."
                        )
                    else:
                        text = (
                            html_bold("❌ Auto zap-out FAILED")
                            + f"\n{pair}: {html_esc(payload.get('error') or 'unknown error')}."
                            + "\nRe-arm or run /zapout manually."
                        )
                    await app.bot.send_message(chat_id, text, parse_mode="HTML")
            elif event == "volume_alert":
                from .discovery import format_volume_alert

                rows = [
                    [_btn(f"⚡ Open — {_pool_tag(p)}", f"open:{p['address']}")]
                    for p in payload.get("pools", [])
                ]
                rows.append([_btn("🔙 Back", "nav:home")])
                await app.bot.send_message(
                    chat_id,
                    format_volume_alert(payload),
                    reply_markup=InlineKeyboardMarkup(rows),
                    parse_mode="HTML",
                )
            elif event == "new_pool":
                from .discovery import format_new_pool_alert

                pool = payload.get("pool", {})
                rows = [
                    [_btn(f"⚡ Open — {_pool_tag(pool)}", f"open:{pool.get('address')}")],
                    [_btn("🔙 Back", "nav:home")],
                ]
                await app.bot.send_message(
                    chat_id,
                    format_new_pool_alert(payload),
                    reply_markup=InlineKeyboardMarkup(rows),
                    parse_mode="HTML",
                )
            elif event == "error":
                await app.bot.send_message(
                    chat_id, f"🔴 Monitor error: {payload.get('error')}"
                )
            elif event == "pnl":
                await app.bot.send_message(
                    chat_id, payload.get("text") or "", parse_mode="HTML"
                )
            elif event == "autofarm":
                pool = payload.get("pool", {})
                name = pool.get("name") or "?"
                text = (
                    html_bold("🤖 Auto-Farm: position opened")
                    + f"\n{name} · {payload.get('amount'):g} SOL · "
                    f"{payload.get('strategy', 'spot').title()} · {payload.get('bins')} bins"
                    + "\nTP/SL/Rebalance armed automatically."
                )
                await app.bot.send_message(chat_id, text, parse_mode="HTML")
            elif event == "rug":
                mint = payload.get("mint", "")
                score = payload.get("score")
                holders = payload.get("holders")
                flags = payload.get("flags") or []
                lines = [
                    html_bold("🚨 RUG-RISK ALERT"),
                    f"Token: `{mint[:12]}...`",
                    f"Flags: {' · '.join(html_bold(f) for f in flags)}",
                ]
                if score is not None:
                    lines.append(f"GMGN score: {score}/100")
                if holders:
                    lines.append(f"Holders: {int(holders):,}")
                lines.append("\nConsider closing the position(s) to SOL.")
                await app.bot.send_message(
                    chat_id, "\n".join(lines), parse_mode="HTML"
                )
            elif event == "recon":
                findings = payload.get("findings") or []
                if not findings:
                    return
                sev = {"high": "🔴", "medium": "🟠", "low": "🟡"}
                lines = [html_bold("🩺 Self-Diagnosis — actionable & misalignment detected")]
                for f in findings[:8]:
                    tag = sev.get(f.get("severity"), "🟡")
                    lines.append(f"{tag} <b>{html_esc(f.get('code',''))}</b> — {html_esc(f.get('detail',''))}")
                lines.append("")
                lines.append("Logged to state for code tracing. You can review with me.")
                await app.bot.send_message(
                    chat_id, "\n".join(lines), parse_mode="HTML"
                )
            elif event == "watcher":
                healed = int(payload.get("healed") or 0)
                await app.bot.send_message(
                    chat_id,
                    f"{html_bold('🩺 Position Watcher')}\n"
                    f"Automatically cleaned up {healed} drained/dead position(s) "
                    f"and recovered their claimable fees.",
                    parse_mode="HTML",
                )
            elif event == "sniper_new_buy":
                mint = payload.get("mint", "")
                cfg = await self._sniper_config()
                amount_sol = float(cfg.get("buy_sol") or 0)
                lines = [
                    html_bold("🎯 SNIPER — New Buy detected"),
                    f"Token: `{mint}`",
                    f"Target bought a fresh token. Recommended buy: "
                    f"<b>{amount_sol:.2f} SOL</b>.",
                ]
                if self.settings.auto_zap_dry_run:
                    lines.append("")
                    lines.append(
                        "🛟 Dry-run: AUTO_ZAP_DRY_RUN is on — Buy button disabled."
                    )
                    kb = self._back_keyboard()
                else:
                    kb = InlineKeyboardMarkup(
                        [
                            [_btn("🟢 Buy now", f"snipbuy:{mint}")],
                            [_btn("🔙 Back", "nav:home")],
                        ]
                    )
                await app.bot.send_message(
                    chat_id, "\n".join(lines), reply_markup=kb, parse_mode="HTML"
                )
            elif event == "sniper_result":
                mint = payload.get("mint", "")
                action = payload.get("action", "")
                trigger = payload.get("trigger")
                ok = bool(payload.get("ok"))
                arrow = "🟢" if ok else "🔴"
                txt = (
                    f"{arrow} <b>Sniper {action}</b>"
                    f"{f' ({trigger})' if trigger else ''}\n"
                    f"Token: `{mint[:14]}...`"
                )
                if not ok and payload.get("error"):
                    txt += f"\n<code>{html_esc(payload['error'])}</code>"
                await app.bot.send_message(chat_id, txt, parse_mode="HTML")
        except Exception as exc:
            logger.exception("notify failed: %s", exc)

    async def _positions_report(self, positions, total) -> list[str]:
        if not positions:
            hint = await self._other_wallet_hint()
            return ["No open DLMM positions found." + (f"\n\n{hint}" if hint else "")]
        blocks: list[str] = []
        enr = await self._enrich_positions(positions)  # {position_address: {label}}
        mcap = await self._position_mcap_factors(positions)
        for i, pos in enumerate(positions, start=1):
            if i > 1:
                blocks.append(DIVIDER)
            st = self.store.positions_state().get(pos.position_address) or {}
            block = format_position(pos, i, state=st, mcap_factor=mcap.get(pos.position_address))
            tp, sl = st.get(TP_KEY), st.get(SL_KEY)
            sl_edge = st.get(SL_EDGE_KEY)
            tp_txt = f"+{tp}%" if tp else "off"
            sl_txt = f"-{sl}%" if sl else "off"
            slp_txt = f"-{sl_edge}%" if sl_edge else "off"
            rebal_txt = "ON" if st.get(REBALANCE_KEY) else "off"
            block += f"\n🎯 TP: {tp_txt} | SL: {sl_txt} | Price SL: {slp_txt} | Rebalance: {rebal_txt}"
            extra = enr.get(pos.position_address)
            if extra:
                block += f"\n{extra}"
            blocks.append(block)
        summary = format_portfolio_summary(total, len(positions))
        return [summary, "", *blocks]

    async def _position_mcap_factors(self, positions: list[Position]) -> dict:
        """{position_address: USD-per-token factor} so the range can render as market cap.

        Market cap = token price (in SOL) × supply × SOL→USD. We derive the factor as
        supply × SOL/USD price (the SOL price is fetched once and cached). Best-effort:
        returns {} when GMGN/supply is unavailable (caller falls back to raw price).
        """
        out: dict = {}
        if not positions or not self.gmgn or not self.gmgn.enabled:
            return out
        sol_usd = getattr(self, "_sol_usd_cache", None)
        if sol_usd is None:
            try:
                summ = await self.gmgn.summary("So11111111111111111111111111111111111111112")
                px = (await self.gmgn.token_info("So11111111111111111111111111111111111111112") or {}).get("price") or {}
                sol_usd = float(px.get("price") or 0) or 0.0
            except Exception:
                sol_usd = 0.0
            self._sol_usd_cache = sol_usd
        if sol_usd <= 0:
            return out
        import asyncio

        sem = asyncio.Semaphore(1)
        seen: dict[str, float] = {}
        for pos in positions:
            mint = pos.token_x_mint
            if not mint:
                continue
            if mint not in seen:
                async with sem:
                    summ = await self.gmgn.summary(mint)
                seen[mint] = float((summ or {}).get("supply") or 0)
            supply = seen.get(mint) or 0
            if supply > 0:
                out[pos.position_address] = supply * sol_usd
        return out

    async def _enrich_positions(self, positions: list[Position]) -> dict:
        """Return {position_address: 'GMGN 5m Vol / Volatility'} lines (best-effort)."""
        out: dict = {}
        if not positions:
            return out
        pools = {
            p.pool_address: p
            for p in positions
            if p.pool_address
        }
        gmgn = await self._gmgn_vols_mint([{ "address": a, "token_x": {"address": p.token_x_mint}} for a, p in pools.items()]) if self.gmgn and self.gmgn.enabled else {}
        vol_cache: dict = {}
        for pos in positions:
            parts = []
            if self.gmgn and self.gmgn.enabled and pos.token_x_mint:
                info = gmgn.get(pos.token_x_mint)
                v5 = (info or {}).get("volume_5m") or 0
                parts.append(f"🔥 GMGN 5m Vol: <b>{fmt_usd(v5)}</b>")
            swing = await self._pool_volatility(pos.pool_address)
            if swing is not None:
                parts.append(f"↕️ Volatility (5m): <b>{vol_tag(swing)}</b>")
            if parts:
                out[pos.position_address] = " · ".join(parts)
        return out

    async def _gmgn_vols_mint(self, pool_objs: list[dict]) -> dict:
        """{mint: {volume_5m}} lightweight via gmgn token_info."""
        out: dict = {}
        if not self.gmgn or not self.gmgn.enabled:
            return out
        for p in pool_objs:
            mint = (p.get("token_x") or {}).get("address", "")
            if not mint or mint in out:
                continue
            try:
                info = await self.gmgn.token_info(mint)
                if info:
                    price = info.get("price") or {}
                    out[mint] = {
                        "volume_5m": self.gmgn._num(price, "volume_5m"),
                    }
            except Exception as exc:  # noqa: BLE001
                logger.warning("gmgn vol enrich failed for %s: %s", mint, exc)
        return out

    async def _pool_volatility(self, pool_address: str) -> float | None:
        """5m volatility (max-min swing %) from the ohlcv endpoint, best-effort."""
        try:
            import time as _t
            import httpx

            now = int(_t.time())
            async with httpx.AsyncClient(
                base_url=self.settings.data_api_base, timeout=15
            ) as h:
                d = (
                    await h.get(
                        f"/pools/{pool_address}/ohlcv",
                        params={"timeframe": "5m", "start_time": now - 900, "end_time": now},
                    )
                ).json()
            candles = (d or {}).get("data") or []
            if len(candles) < 2:
                return None
            hi = max(float(c.get("high") or 0) for c in candles)
            lo = min(float(c.get("low") or 0) for c in candles)
            if lo <= 0:
                return None
            return (hi - lo) / lo * 100.0
        except Exception as exc:  # noqa: BLE001
            logger.warning("pool volatility failed for %s: %s", pool_address, exc)
            return None

    async def _reopened_position_card(self, old_pos, addrs: list[str], timeout_sec: int = 20) -> str | None:
        """Build a position-confirmation card for a freshly re-opened position.

        Returns None (and sends no message) until the new position is actually
        confirmed on-chain AND shows settled data in Meteora's API. This keeps the
        notification truthful — we never claim a position exists before it does.
        """
        import time as _t
        import asyncio as _asyncio

        if not addrs:
            return None
        want = {a[:44] for a in addrs}
        deadline = _t.time() + timeout_sec
        new_pos = None
        while _t.time() < deadline:
            try:
                poss = await self.api.open_positions_for_pool(
                    old_pos.pool_address, self.settings.wallet_address
                )
                candidate = next((p for p in poss if p.position_address in want), None)
                if candidate is not None:
                    # Confirm the position truly exists on-chain with funding.
                    if await self._position_funded_onchain(candidate.position_address):
                        new_pos = candidate
                        break
            except Exception as exc:  # noqa: BLE001
                logger.warning("reopened position fetch failed: %s", exc)
            await _asyncio.sleep(1.0)

        if new_pos is None:
            # Not confirmed on-chain in time -> no message (must match reality).
            return None

        st = self.store.positions_state().get(new_pos.position_address) or {}
        # Settled-data guard: if the API still reports -100% PnL or $0 liquidity,
        # it hasn't settled yet — keep polling, don't show misleading numbers.
        pct = float(new_pos.pnl_pct or 0)
        liq = float(new_pos.liquidity_usd or 0)
        if abs(pct) >= 99.0 or liq <= 0:
            # give it a little more time to settle; if still unsettled, be silent
            while _t.time() < deadline:
                await _asyncio.sleep(1.0)
                try:
                    poss = await self.api.open_positions_for_pool(
                        old_pos.pool_address, self.settings.wallet_address
                    )
                    cand = next((p for p in poss if p.position_address in want), None)
                    if cand is not None:
                        pct = float(cand.pnl_pct or 0)
                        liq = float(cand.liquidity_usd or 0)
                        if abs(pct) < 99.0 and liq > 0:
                            new_pos = cand
                            st = self.store.positions_state().get(new_pos.position_address) or {}
                            break
                except Exception:  # noqa: BLE001
                    continue
            if abs(pct) >= 99.0 or liq <= 0:
                return None

        title = html_bold("🔄 Rebalance completed — new position created")
        mcap = await self._position_mcap_factors([new_pos])
        block = format_position(new_pos, state=st, mcap_factor=mcap.get(new_pos.position_address))
        lines = [title, block]
        tp, sl = st.get(TP_KEY), st.get(SL_KEY)
        slp = st.get(SL_EDGE_KEY)
        rebal_txt = "ON" if st.get(REBALANCE_KEY) else "off"
        lines.append(
            f"🎯 TP: {'+' + str(tp) + '%' if tp else 'off'} | SL: {'-' + str(sl) + '%' if sl else 'off'} "
            f"| Price SL: {'-' + str(slp) + '%' if slp else 'off'} | Rebalance: {rebal_txt}"
        )
        enr = await self._enrich_positions([new_pos])
        extra = enr.get(new_pos.position_address)
        if extra:
            lines.append(extra)
        return "\n".join(lines)

    async def _position_funded_onchain(self, position_address: str) -> bool:
        """True if the position account exists on-chain holding bin shares > 0."""
        try:
            from solana.rpc.async_api import AsyncClient
            from solders.pubkey import Pubkey as _PK
            from .dlmm_ix import decode_position_v2

            async with AsyncClient(self.settings.solana_rpc_url) as client:
                for _ in range(3):
                    info = (
                        await client.get_account_info(
                            _PK.from_string(position_address), "confirmed"
                        )
                    ).value
                    if info is None:
                        return False
                    dec = decode_position_v2(bytes(info.data))
                    if dec is not None and sum(dec[2]) > 0:
                        return True
                    return False
        except Exception:  # noqa: BLE001
            return False
        return False

    def _position_controls_report_keyboard(self, positions) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        for pos in positions:
            rows.append([_btn(f"⚙️ {token_name(pos.token_x)}/{token_name(pos.token_y)} TP/SL", f"ctrls:{pos.position_address}")])
        rows.append([_btn("🔄 Refresh prices", "refresh")])
        rows.append([_btn("🔙 Back", "nav:home")])
        return InlineKeyboardMarkup(rows)

    async def _other_wallet_hint(self) -> str:
        """If another managed wallet has open positions, suggest switching to it."""
        if not self.wallet_store:
            return ""
        active = self.wallet_store.active_name()
        hits = []
        for name in self.wallet_store.wallets():
            if name == active:
                continue
            try:
                addr = self.wallet_store.address_of(name)
                pools, _ = await self.api.open_portfolio(addr)
                n = sum(len(p.get("listPositions") or []) for p in pools)
                if n > 0:
                    hits.append(f"• {name} — `{addr[:10]}…` has <b>{n}</b> open position(s)")
            except Exception:  # noqa: BLE001
                continue
        if not hits:
            return ""
        return ("ℹ️ <b>Positions found on other wallets:</b>\n" + "\n".join(hits)
                + "\n\nSwitch via ⚙️ Settings → 👛 Wallet.")

    def _chunk_blocks(self, blocks: list[str], max_len: int = 3500) -> list[str]:
        chunks: list[str] = []
        cur = ""
        for block in blocks:
            candidate = block if not cur else f"{cur}\n\n{block}"
            if cur and len(candidate) > max_len:
                chunks.append(cur)
                cur = block
            else:
                cur = candidate
        if cur:
            chunks.append(cur)
        return chunks or ["No open DLMM positions found."]

    async def _deliver_positions(self, target, blocks: list[str], positions=None) -> None:
        chunks = self._chunk_blocks(blocks)
        last = len(chunks) - 1
        for i, chunk in enumerate(chunks):
            if i == last:
                markup = (
                    self._position_controls_report_keyboard(positions)
                    if positions
                    else self._report_keyboard()
                )
                await self._emit(target, chunk, markup, parse_mode="HTML")
            else:
                await self._emit(target, chunk, parse_mode="HTML")
            if hasattr(target, "edit_message_text"):
                target = target.message

    async def _do_positions(self, target, query_arg: str = "") -> None:
        positions, _, total = await self.api.all_open_positions(
            self.settings.wallet_address
        )
        if query_arg:
            filtered = [
                p
                for p in positions
                if query_arg in p.pool_address.lower()
                or query_arg in f"{p.token_x}/{p.token_y}".lower()
            ]
            if not filtered:
                await self._emit(target, "No position matches that filter.", self._back_keyboard())
                return
            positions = filtered
        blocks = await self._positions_report(positions, total)
        await self._deliver_positions(target, blocks, positions)

    async def _do_refresh(self, target) -> None:
        try:
            positions, _, total = await self.monitor.scan_once()
        except Exception as exc:
            await self._emit(target, f"Scan failed: {exc}", self._back_keyboard())
            return
        blocks = await self._positions_report(positions, total)
        await self._deliver_positions(target, blocks, positions)

    async def _status_text(self) -> str:
        states = self.store.positions_state()
        try:
            positions, _, _ = await self.api.all_open_positions(self.settings.wallet_address)
            open_addrs = {p.position_address for p in positions}
        except Exception:
            open_addrs = set(states)
        armed = sum(
            1
            for addr, st in states.items()
            if addr in open_addrs
            and (st.get(TP_KEY) or st.get(SL_KEY) or st.get(SL_EDGE_KEY) or st.get(REBALANCE_KEY))
        )
        sol_bal, sol_usd = await self._sol_balance()
        positions_value = await self._positions_value()
        bal_txt = f"{sol_bal:.3f} SOL" if sol_bal is not None else "n/a"
        bal_usd_txt = f"≈ {fmt_usd(sol_usd)}" if sol_usd is not None else "n/a"
        positions_txt = fmt_usd(positions_value) if positions_value is not None else "n/a"
        lines = [
            "📋 Status",
            f"👤 Wallet: `{self.settings.wallet_address}`",
            f"💰 Solana balance: {bal_txt} ({bal_usd_txt})",
            f"🥢 In DLMM positions: {positions_txt}",
            f"⚙️ Auto zap-out executor: {'LIVE' if not self.settings.auto_zap_dry_run else 'DRY RUN'}",
            f"🎯 Zap-out target: SOL",
            f"⏱️ Scan every {self.settings.scan_interval_sec}s",
            f"🛡️ Positions with TP/SL/Rebalance armed: {armed}",
        ]
        if self.settings.discovery_enabled:
            lines.append("📡 Discovery alerts: ON")
            lines.append(f"   📈 5m avg volume > {fmt_usd(self.settings.volume_avg_per_min)}/min")
            lines.append(f"   🔥 GMGN 5m vol > {fmt_usd(self.settings.volume_gmgn_5m_min)} (required)")
            lines.append(f"   🚀 New pools TVL > {fmt_usd(self.settings.new_pool_tvl_threshold)}")
        else:
            lines.append("📡 Discovery alerts: OFF")
        return "\n".join(lines)

    async def _sol_balance(self) -> "tuple[float | None, float | None]":
        sol = None
        usd = None
        try:
            from solana.rpc.async_api import AsyncClient

            async with AsyncClient(self.settings.solana_rpc_url) as client:
                lamports = (
                    await client.get_balance(
                        Pubkey.from_string(self.settings.wallet_address)
                    )
                ).value
            sol = lamports / 1e9
        except Exception as exc:
            logger.warning("sol balance fetch failed: %s", exc)
        price = await self._sol_price_usd()
        if sol is not None and price is not None:
            usd = sol * price
        return sol, usd

    async def _positions_value(self) -> float | None:
        try:
            positions, _, _ = await self.api.all_open_positions(
                self.settings.wallet_address
            )
            return sum(p.liquidity_usd for p in positions)
        except Exception as exc:
            logger.warning("positions value fetch failed: %s", exc)
            return None

    async def _find_positions(self) -> list:
        positions, _, _ = await self.api.all_open_positions(self.settings.wallet_address)
        return positions

    def _mark_user_closed(self, position_address: str) -> None:
        """Mark a position as manually closed by the user.

        This tells the monitor to stop auto-rebalancing / TP / SL / auto-arming it,
        so a manual zap-out isn't immediately followed by a rebalance attempt on an
        already-closed position.
        """
        try:
            st = dict(self.store.positions_state().get(position_address) or {})
            st[USER_CLOSED_KEY] = True
            self.store.set_position_state(position_address, st)
        except Exception as exc:  # noqa: BLE001
            logger.warning("mark_user_closed failed for %s: %s", position_address, exc)

    async def _sniper_buy(self, query, mint: str) -> None:
        """Manually buy a freshly-detected snipe token (from the Buy button)."""
        if self.settings.auto_zap_dry_run:
            await self._emit(
                query,
                "🛟 Dry-run: no transaction sent. Set AUTO_ZAP_DRY_RUN=false for live sniping.",
                self._back_keyboard(),
            )
            return
        cfg = await self._sniper_config()
        amount_sol = float(cfg.get("buy_sol") or 0.2)
        prog = await query.message.edit_text(
            f"🎯 Sniping {amount_sol:.2f} SOL into `{mint[:14]}...`…\n{progress_bar(4)}",
            parse_mode="HTML",
        )

        async def on_progress(pct: int, label: str) -> None:
            try:
                await prog.edit_text(
                    f"🎯 Sniping {amount_sol:.2f} SOL into `{mint[:14]}...`…\n"
                    f"{progress_bar(pct)} <i>{label}</i>",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        try:
            res = await self.executor.sniper_buy(
                mint, amount_sol, on_progress=on_progress
            )
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": str(exc)}
        if res.get("ok"):
            text = (
                f"🎯 Sniping {amount_sol:.2f} SOL into `{mint[:14]}...`…\n"
                f"{progress_bar(100)}\n\n✅ <b>Buy executed</b> — `{mint}`"
            )
            kb = InlineKeyboardMarkup(
                [[_btn("🔴 Sell now", f"snipsell:{mint}")], [_btn("🔙 Back", "nav:home")]]
            )
        else:
            text = (
                f"🎯 Sniping {amount_sol:.2f} SOL into `{mint[:14]}...`…\n"
                f"{progress_bar(100)}\n\n❌ <b>Buy failed</b>:\n"
                f"<code>{html_esc(res.get('error') or 'unknown')}</code>"
            )
            kb = self._back_keyboard()
        await prog.edit_text(text, parse_mode="HTML", reply_markup=kb)

    async def _sniper_sell(self, query, mint: str) -> None:
        if self.settings.auto_zap_dry_run:
            await self._emit(
                query,
                "🛟 Dry-run: no transaction sent. Set AUTO_ZAP_DRY_RUN=false for live sniping.",
                self._back_keyboard(),
            )
            return
        prog = await query.message.edit_text(
            f"🔴 Selling `{mint[:14]}...`…\n{progress_bar(4)}", parse_mode="HTML"
        )
        try:
            res = await self.executor.sniper_sell(mint)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": str(exc)}
        if res.get("ok"):
            text = f"🌴 Selling `{mint[:14]}...`…\n{progress_bar(100)}\n\n✅ <b>Sold to SOL</b>"
        else:
            text = (
                f"🌴 Selling `{mint[:14]}...`…\n{progress_bar(100)}\n\n"
                f"❌ <b>Sell failed</b>:\n"
                f"<code>{html_esc(res.get('error') or 'unknown')}</code>"
            )
        await prog.edit_text(
            text, parse_mode="HTML", reply_markup=self._back_keyboard()
        )

    def _controls_text(self, pos, st: dict) -> str:
        tp, sl = st.get(TP_KEY), st.get(SL_KEY)
        sl_edge = st.get(SL_EDGE_KEY)
        tp_txt = f"+{tp}%" if tp else "off"
        sl_txt = f"-{sl}%" if sl else "off"
        slp_expl = (
            f" — zap when price falls > {float(sl_edge):.0f}% below lower range edge"
            if sl_edge
            else ""
        )
        slp_txt = f"-{sl_edge}% below range" if sl_edge else "off"
        rebal_txt = f"ON (+{self.settings.rebalance_up_pct:.0f}% above range)" if bool(st.get(REBALANCE_KEY)) else "off"
        return (
            f"🎯 {token_name(pos.token_x)}/{token_name(pos.token_y)} — TP/SL\n"
            f"(against your PnL %)\n"
            f"📈 Current PnL: {fmt_pct(pos.pnl_pct)}\n"
            f"✅ TP: {tp_txt}   🛑 SL: {sl_txt}\n"
            f"🛡 Price SL: {slp_txt}{slp_expl}\n"
            f"🔁 Auto Rebalance: {rebal_txt}\n\n"
            "TP fires when PnL ≥ your level; SL when PnL ≤ its level:"
        )

    def _controls_keyboard(self, addr: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [_btn("⚡ Zap Out Now", f"zapout:{addr}")],
                [_btn("Set TP", f"tpsl:{addr}:tp"), _btn("Set SL", f"tpsl:{addr}:sl")],
                [_btn("Set SL (Price)", f"tpsl:{addr}:slp")],
                [_btn("🔁 Auto Rebalance", f"rebal:{addr}")],
                [_btn("Turn off TP", f"off:{addr}:tp"), _btn("Turn off SL", f"off:{addr}:sl")],
                [_btn("Turn off SL (Price)", f"off:{addr}:slp")],
                [_btn("🔙 Back", "nav:home")],
            ]
        )

    async def _toggle_rebalance(self, query, addr: str) -> None:
        st = self.store.positions_state().get(addr) or {}
        cur = bool(st.get(REBALANCE_KEY))
        used = st.get(USED_KEY) or {}
        used.pop("rebal", None)
        next_state = not cur
        new_st = {**st, REBALANCE_KEY: next_state, USED_KEY: used}
        if next_state:
            # Re-enabling should arm rebalance immediately (clear any cooldown).
            new_st.pop(REBAL_FIRED_AT_KEY, None)
        st = new_st
        self.store.set_position_state(addr, st)
        positions = await self._find_positions()
        pos = next((p for p in positions if p.position_address == addr), None)
        if pos is None:
            await self._emit(query, "Position not found.", self._back_keyboard())
            return
        state_txt = "ON" if st.get(REBALANCE_KEY) else "OFF"
        await self._emit(
            query,
            f"🔁 Auto Rebalance {state_txt}.\n\n" + self._controls_text(pos, st),
            self._controls_keyboard(addr),
        )

    async def _open_controls(self, query, addr: str) -> None:
        positions = await self._find_positions()
        pos = next((p for p in positions if p.position_address == addr), None)
        if pos is None:
            await self._emit(query, "Position not found or already closed.", self._back_keyboard())
            return
        st = self.store.positions_state().get(addr) or {}
        await self._emit(query, self._controls_text(pos, st), self._controls_keyboard(addr))

    async def _open_pct_chooser(self, query, addr: str, side: str) -> None:
        positions = await self._find_positions()
        pos = next((p for p in positions if p.position_address == addr), None)
        if pos is None:
            await self._emit(query, "Position not found or already closed.", self._back_keyboard())
            return
        pair = f"{token_name(pos.token_x)}/{token_name(pos.token_y)}"
        if side == "tp":
            title, opts = f"🎯 Set TP for {pair}", [(f"+{v}%", v) for v in TP_OPTIONS]
        elif side == "slp":
            title, opts = (
                f"🛡 Set SL (price) for {pair}\n"
                "(zap when price falls below the lower range edge)",
                [(f"-{v}%", v) for v in SL_PRICE_OPTIONS],
            )
        else:
            title, opts = f"🛑 Set SL for {pair}", [(f"-{v}%", v) for v in SL_OPTIONS]
        rows = [[_btn(label, f"setside:{addr}:{side}:{value}")] for label, value in opts]
        rows.append([_btn("🔙 Back", f"ctrls:{addr}")])
        await self._emit(query, f"{title}\n\nPick a level:", InlineKeyboardMarkup(rows))

    async def _set_side(self, query, addr: str, side: str, pct: float) -> None:
        st = self.store.positions_state().get(addr) or {}
        key = {"tp": TP_KEY, "sl": SL_KEY, "slp": SL_EDGE_KEY}[side]
        used = st.get(USED_KEY) or {}
        used.pop(key, None)
        st = {**st, key: abs(float(pct)), USED_KEY: used}
        self.store.set_position_state(addr, st)
        positions = await self._find_positions()
        pos = next((p for p in positions if p.position_address == addr), None)
        if pos is None:
            await self._emit(query, "Position not found.", self._back_keyboard())
            return
        if side == "slp":
            label = f"-{abs(float(pct))}% below range"
        else:
            label = f"+{abs(float(pct))}%" if side == "tp" else f"-{abs(float(pct))}%"
        await self._emit(
            query,
            f"✅ {side.upper()} set to {label} (evaluated vs PnL).\n\n"
            + self._controls_text(pos, st),
            self._controls_keyboard(addr),
        )

    async def _turn_off(self, query, addr: str, side: str) -> None:
        st = self.store.positions_state().get(addr) or {}
        key = {"tp": TP_KEY, "sl": SL_KEY, "slp": SL_EDGE_KEY}[side]
        st = {**st, key: None}
        self.store.set_position_state(addr, st)
        positions = await self._find_positions()
        pos = next((p for p in positions if p.position_address == addr), None)
        if pos is None:
            await self._emit(query, "Position not found.", self._back_keyboard())
            return
        await self._emit(
            query,
            f"🛑 {side.upper()} disabled.\n\n" + self._controls_text(pos, st),
            self._controls_keyboard(addr),
        )

    async def _nav_action(self, query, action: str) -> None:
        if action == "home":
            await query.answer()
            await query.message.reply_text(
                HOME_TEXT, reply_markup=self._home_keyboard()
            )
            return
        if action == "positions":
            await self._do_positions(query)
            return
        if action == "best":
            await self._best_pools(query)
            return
        if action == "fresh":
            await self._fresh_pools(query)
            return
        if action == "autofarm":
            await self._autofarm_menu(query)
            return
        if action == "sniper":
            await self._sniper_menu(query)
            return
        if action == "pnl":
            await self._pnl_menu(query)
            return
        if action == "status":
            await self._emit(query, await self._status_text(), self._back_keyboard())
            return
        if action.startswith("settings"):
            await self._settings_menu(query, action)
            return
        if action == "tpsl":
            positions = await self._find_positions()
            if not positions:
                await self._emit(query, "No open positions found.", self._back_keyboard())
                return
            rows = [
                [_btn(f"🥢 {token_name(p.token_x)}/{token_name(p.token_y)}", f"ctrls:{p.position_address}")]
                for p in positions
            ]
            rows.append([_btn("🔙 Back", "nav:home")])
            await self._emit(query, "🎯 Choose a position:", InlineKeyboardMarkup(rows))
            return

    async def _attach_scores(self, pools: list[dict]) -> dict:
        """Return {pool_address: {score, volume_5m}} for the given pools (cached, throttled)."""
        scores: dict = {}
        if not self.gmgn.enabled:
            return scores
        import asyncio

        sem = asyncio.Semaphore(1)
        for p in pools:
            mint = (p.get("token_x") or {}).get("address", "")
            async with sem:
                summ = await self.gmgn.summary(mint)
            if summ is not None:
                scores[p.get("address")] = summ
        return scores

    async def _gmgn_vols(self, pools: list[dict]) -> dict:
        """Lightweight {pool_address: {volume_5m, holders}} using only token/info (1 req each)."""
        out: dict = {}
        if not self.gmgn.enabled:
            return out
        for p in pools:
            mint = (p.get("token_x") or {}).get("address", "")
            info = await self.gmgn.token_info(mint) if mint else None
            if info:
                price = info.get("price") or {}
                out[p.get("address")] = {
                    "volume_5m": self.gmgn._num(price, "volume_5m"),
                    "holders": self.gmgn._num(info, "holder_count"),
                }
        return out

    async def _best_pools(self, target) -> None:
        await self._render_list(target, "Best Pools", self._best_pools_payload)

    @staticmethod
    def _zap_report_html(f: dict) -> str:
        lines = [html_bold("🛡️ Zap-out report")]
        pnl = f.get("pnl_pct")
        lines.append(
            f"✅ Position closed at {fmt_pct(pnl)}"
            if pnl is not None
            else "✅ Position closed"
        )
        swapped = f.get("token_swapped")
        left = f.get("token_left")
        if swapped is None or left is None:
            lines.append("⚠️ Token balance could not be verified (RPC blip) — check wallet manually")
        elif swapped:
            lines.append("✅ Token swapped to SOL")
        else:
            lines.append("❌ Token NOT swapped — needs manual swap")
        if left is not None:
            lines.append(
                "✅ No token leftover"
                if left <= 1e-6
                else f"⚠️ Token leftover: {left:g}"
            )
        sol = f.get("sol_balance")
        if sol is not None:
            lines.append(f"✅ SOL Balance: {sol:.4f} SOL")
        return "\n".join(lines)

    async def _render_list(self, target, title: str, payload_fn) -> None:
        """Show a 'loading' status first, then replace it with the result (no spam)."""
        editable = None
        if hasattr(target, "edit_text"):
            try:
                await target.edit_text(f"⏳ Loading {title}…", parse_mode="HTML")
                editable = target
            except Exception:
                editable = None
        if editable is None:
            try:
                editable = await target.reply_text(
                    f"⏳ Loading {title}…", parse_mode="HTML"
                )
            except Exception:
                editable = None
        try:
            text, rows = await payload_fn()
        except Exception as exc:
            text = f"{title} fetch failed: {exc}"
            rows = []
        kb = InlineKeyboardMarkup(rows) if rows else self._back_keyboard()
        if editable is not None:
            try:
                if hasattr(editable, "edit_text"):
                    await editable.edit_text(text, parse_mode="HTML", reply_markup=kb)
                else:
                    await editable.edit_message_text(
                        text, parse_mode="HTML", reply_markup=kb
                    )
                return
            except Exception:
                pass
        try:
            await target.reply_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception:
            pass

    async def _best_pools_payload(self) -> "tuple[str, list]":
        import time

        import httpx

        base = self.settings.data_api_base
        now_s = int(time.time())
        endpoints = base + "/pools"
        async with httpx.AsyncClient(base_url=base, timeout=30) as h:
            j = (
                await h.get(
                    endpoints,
                    params={
                        "page": 1,
                        "page_size": 100,
                        "sort_by": "volume_30m:desc",
                        "filter_by": "volume_5m>1",
                    },
                )
            ).json()
            raw = j.get("data") or []
            cands = [p for p in raw if is_sol_meme_pool(p, self._excluded())][:80]
            sem = asyncio.Semaphore(10)

            async def vol5m(addr: str) -> tuple:
                async with sem:
                    try:
                        o = (
                            await h.get(
                                f"/pools/{addr}/ohlcv",
                                params={
                                    "timeframe": "5m",
                                    "start_time": now_s - 15 * 60,
                                    "end_time": now_s,
                                },
                            )
                        ).json()
                        candles = o.get("data") or []
                        v = float(candles[-1]["volume"]) if candles else 0.0
                        return (v, swing_percent(candles))
                    except Exception:
                        return (0.0, None)

            vols = await asyncio.gather(*(vol5m(p.get("address", "")) for p in cands))

        results = []
        for p, v in zip(cands, vols):
            if v[0] <= 0:
                continue
            pcm = p.get("pool_config") or {}
            fee = float(pcm.get("base_fee_pct") or 0)
            results.append(
                {
                    **p,
                    "vol5": v[0],
                    "swing": v[1],
                    "fees5": v[0] * (fee / 100.0),
                    "age_ms": now_s * 1000 - (p.get("created_at") or now_s * 1000),
                }
            )
        results.sort(key=lambda x: (-x["vol5"], -x["fees5"]))
        if not results:
            return "🏆 Best Pools — no 5m activity right now.", []
        shortlist = results[:15]
        vols = await self._gmgn_vols(shortlist)
        gmgn_min = float(getattr(self.settings, "best_pools_gmgn_vol_min", 30000))
        feed_vol_min = float(getattr(self.settings, "feeds_vol_min", 2.5))
        top = [
            p
            for p in shortlist
            if (vols.get(p["address"]) or {}).get("volume_5m", 0) >= gmgn_min
            and (p.get("swing") is None or p.get("swing", 0) >= feed_vol_min)
        ][:10]
        if not top:
            return (
                f"🏆 <b>Best Pools</b> — no pool meets GMGN vol ≥ {fmt_usd(gmgn_min)} "
                f"and 5m volatility ≥ {feed_vol_min}% right now.",
                [],
            )
        scores = await self._attach_scores(top)
        lines = [
            f"🏆 <b>Best Pools</b> — GMGN 5m vol ≥ {fmt_usd(gmgn_min)} · "
            f"volatility ≥ {feed_vol_min}%"
        ]

        def age(ms: int) -> str:
            m = int(ms / 60000)
            if m < 60:
                return f"{m}m"
            h, mm = divmod(m, 60)
            if h < 24:
                return f"{h}h{mm}m"
            d, hh = divmod(h, 24)
            return f"{d}d{hh}h"

        rows = []
        for i, p in enumerate(top, start=1):
            name = p.get("name") or "?"
            tx = p.get("token_x") or {}
            holders = tx.get("holders") or 0
            fee = (p.get("pool_config") or {}).get("base_fee_pct") or 0
            lines.append(DIVIDER)
            lines.append(f"<b>{i}. {name}</b>")
            lines.append(
                f"Age {age(p['age_ms'])} | Base Fee {fee}% | TVL {fmt_usd(float(p.get('tvl') or 0))}"
            )
            lines.append(
                f"Vol(5m) {fmt_usd(p['vol5'])} | Avg Vol/Min {fmt_usd(p['vol5'] / 5)}"
            )
            s = scores.get(p.get("address"))
            if s is not None:
                sc = s.get("score")
                mark = "✅" if sc >= 60 else ("⚠️" if sc >= 40 else "❌")
                lines.append(f"Audit {mark} <b>{sc}/100</b>")
                vol5 = s.get("volume_5m") or 0
                if vol5 > 0:
                    lines.append(f"🔥 GMGN 5m Vol: <b>{fmt_usd(vol5)}</b> ({s.get('holders', 0):,} holders)")
            swing = p.get("swing")
            if swing is not None:
                lines.append(f"Volatility (5m): <b>{vol_tag(swing)}</b>")
            lines.append(
                f"Holders {int(holders):,} | Avg Fees/Min ≈ {fmt_usd(p['fees5'] / 5)}"
            )
            lines.append(f"  {token_name(p.get('address', ''))}")
            rows.append([_btn(f"⚡ Open — {_pool_tag(p)}", f"open:{p.get('address')}")])
        lines.append(DIVIDER)
        rows.append([_btn("🔄 Refresh", "best_refresh")])
        rows.append([_btn("🔙 Back", "nav:home")])
        return "\n".join(lines), rows

    async def _fresh_pools(self, target) -> None:
        await self._render_list(target, "Fresh Pools", self._fresh_pools_payload)

    async def _fresh_pools_payload(self) -> "tuple[str, list]":
        import time

        import httpx

        base = self.settings.data_api_base
        now_ms = int(time.time() * 1000)
        fresh_ms = self.settings.new_pool_fresh_minutes * 60_000
        threshold = float(self.settings.new_pool_tvl_threshold)
        async with httpx.AsyncClient(base_url=base, timeout=30) as h:
            j = (
                await h.get(
                    "/pools",
                    params={
                        "page": 1,
                        "page_size": 100,
                        "sort_by": "pool_created_at:desc",
                    },
                )
            ).json()
        cands = [p for p in (j.get("data") or []) if is_sol_meme_pool(p, self._excluded())][:100]
        fresh = [
            p
            for p in cands
            if (now_ms - (p.get("created_at") or 0)) <= fresh_ms
            and (float(p.get("tvl") or 0) >= threshold)
        ]
        fresh.sort(key=lambda x: -float(x.get("tvl") or 0))
        top = fresh[:10]
        scores = await self._attach_scores(top)
        fresh_h = self.settings.new_pool_fresh_minutes / 60
        fresh_lbl = f"{fresh_h:g}h" if fresh_h >= 1 else f"{self.settings.new_pool_fresh_minutes:g}m"
        if not top:
            return (
                f"🧪 <b>Fresh Pools</b>\n\n"
                f"No new pools in the last <b>{fresh_lbl}</b> with "
                f"TVL &gt; <b>{fmt_usd(threshold)}</b> right now.\n\n"
                f"New pools appear here as soon as they cross ${int(threshold):,} TVL.",
                [[_btn("🔄 Refresh", "fresh_refresh")], [_btn("🔙 Back", "nav:home")]],
            )
        lines = [
            f"🧪 <b>Fresh Pools</b> — newest with TVL &gt; <b>{fmt_usd(threshold)}</b>, "
            f"created &lt;<b>{fresh_lbl}</b>"
        ]

        def age(ms: int) -> str:
            m = int(ms / 60000)
            if m < 60:
                return f"{m}m"
            h, mm = divmod(m, 60)
            return f"{h}h{mm}m"

        rows = []
        for i, p in enumerate(top, start=1):
            name = p.get("name") or "?"
            tx = p.get("token_x") or {}
            holders = tx.get("holders") or 0
            fee = (p.get("pool_config") or {}).get("base_fee_pct") or 0
            lines.append(DIVIDER)
            lines.append(f"<b>{i}. {name}</b>")
            lines.append(
                f"Age {age(now_ms - (p.get('created_at') or now_ms))} | "
                f"Base Fee {fee}% | TVL {fmt_usd(float(p.get('tvl') or 0))}"
            )
            lines.append(f"Holders {int(holders):,}")
            s = scores.get(p.get("address"))
            if s is not None:
                sc = s.get("score")
                mark = "✅" if sc >= 60 else ("⚠️" if sc >= 40 else "❌")
                lines.append(f"Audit {mark} <b>{sc}/100</b>")
                vol5 = s.get("volume_5m") or 0
                if vol5 > 0:
                    lines.append(f"🔥 GMGN 5m Vol: <b>{fmt_usd(vol5)}</b>")
            lines.append(f"  {token_name(p.get('address', ''))}")
            rows.append([_btn(f"⚡ Open — {_pool_tag(p)}", f"open:{p.get('address')}")])
        lines.append(DIVIDER)
        rows.append([_btn("🔄 Refresh", "fresh_refresh")])
        rows.append([_btn("🔙 Back", "nav:home")])
        return "\n".join(lines), rows

    # ---------- Auto-Farm ----------

    async def cmd_autofarm(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        await self._autofarm_menu(update.message)

    async def cmd_pnl(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        await self._pnl_menu(update.message)

    async def cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        await self._settings_menu(update.message, "settings")

    async def _pnl_menu(self, target) -> None:
        from .pnl import month_realized, recent_daily_brief, today_realized

        today = today_realized(self.store)
        month = month_realized(self.store)
        brief = recent_daily_brief(self.store)
        lines = [
            "📅 <b>PNL Report</b>",
            f"Today (WIB): <b>{'+' if today >= 0 else ''}${today:,.2f}</b>",
            f"Month-to-date: <b>{'+' if month >= 0 else ''}${month:,.2f}</b>",
        ]
        # current unrealized
        try:
            _, _, total = await self.api.all_open_positions(self.settings.wallet_address)
            unreal = float((total or {}).get("pnl") or 0)
            lines.append(f"Open positions (unrealized): <b>{'+' if unreal >= 0 else ''}${unreal:,.2f}</b>")
        except Exception:
            pass
        lines.append("")
        lines.append("Day-by-day:")
        lines.append(brief)
        text = "\n".join(lines) + "\n\nDaily report sent daily at 01:00 WIB."
        rows = [[_btn("🔄 Refresh", "pnl_refresh")], [_btn("🔙 Back", "nav:home")]]
        await self._emit(target, text, InlineKeyboardMarkup(rows), parse_mode="HTML")

    async def _autofarm_config(self) -> dict:
        if getattr(self, "autofarm", None) is not None:
            return self.autofarm.config()
        from .autofarm import DEFAULTS

        return {**DEFAULTS}

    async def _autofarm_save(self, cfg: dict) -> None:
        if getattr(self, "autofarm", None) is not None:
            self.autofarm.save_config(cfg)

    def _autofarm_summary(self, cfg: dict) -> list[str]:
        on = "▶️ ON" if cfg.get("enabled") else "⏸ OFF"
        if cfg.get("enabled") and cfg.get("paused"):
            on = "⏸ PAUSED"
        srcs = cfg.get("sources") or []
        src_lbl = ", ".join(
            s.capitalize() for s in ("best", "fresh", "alert") if s in srcs
        ) or "—"
        return [
            f"🤖 <b>Auto-Farm</b> — {on}",
            f"💰 Budget: {cfg.get('total_budget'):g} SOL  "
            f"· Max: {cfg.get('max_positions')}  "
            f"· {cfg.get('budget_per_position'):g}/pos",
            f"🧭 {cfg.get('strategy','spot').title()} · {cfg.get('bins')} bins",
            f"📡 Sources: {src_lbl}",
            f"🔥 GMGN 5m vol ≥ {fmt_usd(cfg.get('gmgn_vol_min',0))}",
            f"🎯 TP +{cfg.get('tp'):g}% · SL −{cfg.get('sl'):g}% · "
            f"Rebalance {'ON' if cfg.get('rebalance') else 'OFF'}",
            "🛡️ Safety gate (internal): SOL-meme + score ≥ 50 + MC ≥ <b>"
            f"{self.settings.auto_farm_mc_min:,.0f}</b> + fees ≥ "
            f"<b>{self.settings.auto_farm_fee_sol_min:g} SOL</b> + "
            f"volatility ≥ <b>{self.settings.auto_farm_vol_min:g}%</b>",
        ]

    def _autofarm_keyboard(self, cfg: dict) -> InlineKeyboardMarkup:
        srcs = cfg.get("sources") or []

        def src_btn(label: str, key: str):
            mark = "✅" if key in srcs else "⬜"
            return _btn(f"{mark} {label}", f"af:src:{key}")

        def vol_btn(label: str, val: int):
            mark = "✅" if int(cfg.get("gmgn_vol_min", 50000)) == val else ""
            return _btn(f"{mark}≥{label}", f"af:gmgn:{val}")

        def tp_btn(val: int):
            mark = "✅" if int(cfg.get("tp", 0)) == val else ""
            return _btn(f"{mark}+{val}%", f"af:tp:{val}")

        def sl_btn(val: int):
            mark = "✅" if int(cfg.get("sl", 0)) == val else ""
            return _btn(f"{mark}−{val}%", f"af:sl:{val}")

        return InlineKeyboardMarkup(
            [
                [_btn("💰 Set Budget", "af:num:total_budget"),
                 _btn("🔢 Max Positions", "af:num:max_positions")],
                [_btn("💵 Budget / Position", "af:num:budget_per_position")],
                [_btn("🧭 Spot", "af:strategy:spot"), _btn("🧭 Bid-Ask", "af:strategy:bidask")],
                [_btn("🪙 50 bins", "af:bins:50"), _btn("🪙 70 bins", "af:bins:70")],
                [_btn("───── Select Sources ─────", "noop")],
                [src_btn("Best Pools", "best"), src_btn("Fresh", "fresh"), src_btn("High Alert", "alert")],
                [_btn("───── GMGN 5m Volume ─────", "noop")],
                [vol_btn("$30K", 30000), vol_btn("$50K", 50000),
                 vol_btn("$75K", 75000), vol_btn("$100K", 100000)],
                [_btn("───── TP / SL ─────", "noop")],
                [tp_btn(5), tp_btn(10), tp_btn(15), tp_btn(20)],
                [sl_btn(5), sl_btn(10), sl_btn(15), sl_btn(20)],
                [_btn("🔁 Rebalance Toggle", "af:rebal")],
                [_btn("▶️ Enable", "af:enable"), _btn("⏸ Pause", "af:pause")],
                [_btn("🔙 Back to Auto-Farm", "nav:autofarm")],
            ]
        )

    async def _autofarm_menu(self, target) -> None:
        cfg = await self._autofarm_config()
        text = (
            "🤖 <b>Auto-Farm</b> — autonomous manager.\n"
            "Set your rules below, then tap <b>▶️ Enable</b> (stays OFF until you do). "
            "It opens one-side SOL positions on qualifying pools and arms "
            "TP/SL/Rebalance automatically.\n\n"
            + "\n".join(self._autofarm_summary(cfg))
            + "\n\nTap to adjust:"
        )
        await self._emit(target, text, self._autofarm_keyboard(cfg), parse_mode="HTML")

    async def _sniper_config(self) -> dict:
        from .sniper import SNIPER_DEFAULTS

        if getattr(self, "sniper", None) is not None:
            return self.sniper.config()
        cfg = self.store.get("sniper_config") or {}
        return {**SNIPER_DEFAULTS, **cfg}

    async def _sniper_save(self, cfg: dict) -> None:
        if getattr(self, "sniper", None) is not None:
            self.sniper.save_config(cfg)
        else:
            from .sniper import SNIPER_DEFAULTS

            self.store.set("sniper_config", {**SNIPER_DEFAULTS, **cfg})

    def _sniper_text(self, cfg: dict) -> str:
        mode_lbl = "AUTO" if (cfg.get("mode") or "manual") == "auto" else "MANUAL"
        held = self.store.get("sniper_positions") or {}
        n_open = sum(1 for v in held.values() if not v.get("sold"))
        return "\n".join(
            [
                "🎯 <b>Sniper</b> — watches the target wallet for new buys.",
                f"Mode: <b>{mode_lbl}</b>",
                f"💵 Buy: {cfg.get('buy_sol'):g} SOL  ·  ⏱ Hold: {cfg.get('hold_sec')}s",
                f"🎯 TP +{cfg.get('tp_pct'):g}% · SL −{cfg.get('sl_pct'):g}%",
                f"📦 Open snipe positions: <b>{n_open}</b>",
                "",
                "Tap to adjust:",
            ]
        )

    def _sniper_keyboard(self, cfg: dict) -> InlineKeyboardMarkup:
        mode = (cfg.get("mode") or "manual").lower()

        def mode_btn(label: str, key: str):
            mark = "✅" if mode == key else ""
            return _btn(f"{mark} {label}", f"snip:mode:{key}")

        def buy_btn(label: str, val: float):
            mark = "✅" if float(cfg.get("buy_sol", 0.2)) == val else ""
            return _btn(f"{mark}{label}", f"snip:buy:{val}")

        def hold_btn(val: int):
            mark = "✅" if int(cfg.get("hold_sec", 7)) == val else ""
            return _btn(f"{mark}{val}s", f"snip:hold:{val}")

        tp = float(cfg.get("tp_pct", 15.0))
        sl = float(cfg.get("sl_pct", 10.0))
        rows = [
            [mode_btn("Manual", "manual"), mode_btn("Auto", "auto")],
            [buy_btn("0.1", 0.1), buy_btn("0.2", 0.2), buy_btn("0.5", 0.5), buy_btn("1.0", 1.0)],
            [hold_btn(5), hold_btn(7), hold_btn(15), hold_btn(30)],
            [_btn(f"🎯 TP {tp:g}% / SL {sl:g}%", "snip:tpsl")],
            [_btn("🔙 Back", "nav:home")],
        ]
        return InlineKeyboardMarkup(rows)

    async def _sniper_menu(self, query) -> None:
        cfg = await self._sniper_config()
        await self._emit(query, self._sniper_text(cfg), self._sniper_keyboard(cfg), parse_mode="HTML")

    async def _sniper_set(self, query, field: str, value) -> None:
        cfg = await self._sniper_config()
        cfg[field] = value
        await self._sniper_save(cfg)
        await self._sniper_menu(query)

    async def _sniper_toggle_tpsl(self, query) -> None:
        cfg = await self._sniper_config()
        tp = float(cfg.get("tp_pct") or 0)
        sl = float(cfg.get("sl_pct") or 0)
        # Cycle a preset TP/SL pair.
        pairs = [(10, 5), (15, 10), (20, 15)]
        i = 0
        for idx, (t, s) in enumerate(pairs):
            if abs(tp - t) < 0.01 and abs(sl - s) < 0.01:
                i = idx
                break
        t_next, s_next = pairs[(i + 1) % len(pairs)]
        cfg["tp_pct"] = t_next
        cfg["sl_pct"] = s_next
        await self._sniper_save(cfg)
        await self._sniper_menu(query)

    async def _af_update(self, query, updater, label: str = "") -> None:
        cfg = await self._autofarm_config()
        result = updater(cfg)
        if inspect.isawaitable(result):
            await result
        await self._autofarm_save(cfg)
        await self._emit(query, self._af_text(cfg), self._autofarm_keyboard(cfg), parse_mode="HTML")

    def _af_text(self, cfg: dict) -> str:
        return "\n".join(self._autofarm_summary(cfg)) + "\n\nTap to adjust:"

    async def _af_num(self, query, context, field: str) -> None:
        context.user_data["af_num"] = field
        await self._emit(
            query,
            f"Reply with a number for <b>{field.replace('_', ' ')}</b>:",
            InlineKeyboardMarkup([[_btn("🔙 Back to Auto-Farm", "nav:autofarm")]]),
            parse_mode="HTML",
        )

    async def _af_strategy(self, query, strat: str) -> None:
        await self._af_update(query, lambda c: c.update({"strategy": strat}))

    async def _af_bins(self, query, bins: int) -> None:
        await self._af_update(query, lambda c: c.update({"bins": int(bins)}))

    async def _af_gmgn(self, query, val: int) -> None:
        await self._af_update(query, lambda c: c.update({"gmgn_vol_min": float(val)}))

    async def _af_tp(self, query, val: int) -> None:
        await self._af_update(query, lambda c: c.update({"tp": float(val)}))

    async def _af_sl(self, query, val: int) -> None:
        await self._af_update(query, lambda c: c.update({"sl": float(val)}))

    async def _af_rebal(self, query) -> None:
        async def upd(c):
            c["rebalance"] = not bool(c.get("rebalance"))
        await self._af_update(query, upd)

    async def _af_src(self, query, src: str) -> None:
        async def upd(c):
            srcs = list(c.get("sources") or [])
            if src in srcs:
                srcs.remove(src)
            else:
                srcs.append(src)
            c["sources"] = srcs
        await self._af_update(query, upd)

    async def _af_enable(self, query) -> None:
        cfg = await self._autofarm_config()
        cfg["enabled"] = True
        cfg["paused"] = False
        await self._autofarm_save(cfg)
        await self._emit(query, self._af_text(cfg), self._autofarm_keyboard(cfg), parse_mode="HTML")
        try:
            await query.message.reply_text(
                f"🤖 <b>Auto-Farm ENABLED</b>\n\n"
                f"Scanning every {self.settings.automation_interval_sec}s for qualifying pools.\n"
                f"Up to <b>{cfg.get('max_positions')}</b> open positions at "
                f"<b>{cfg.get('budget_per_position'):g} SOL</b> each "
                f"({cfg.get('strategy','spot').title()} · {cfg.get('bins')} bins).\n\n"
                f"TP/SL/Rebalance are armed automatically. You'll get a notification "
                f"whenever a position is opened.\n"
                f"Tap <b>⏸ Pause</b> (or /autofarm) to stop it anytime.",
                parse_mode="HTML",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("autofarm enable msg failed: %s", exc)

    async def _af_pause(self, query) -> None:
        cfg = await self._autofarm_config()
        cfg["paused"] = True
        await self._autofarm_save(cfg)
        await self._emit(query, self._af_text(cfg), self._autofarm_keyboard(cfg), parse_mode="HTML")
        try:
            await query.message.reply_text(
                "⏸ <b>Auto-Farm PAUSED</b> — no new positions will be opened. "
                "Existing positions keep their TP/SL/Rebalance. "
                "Tap <b>▶️ Enable</b> to resume.",
                parse_mode="HTML",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("autofarm pause msg failed: %s", exc)


    async def cmd_best(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        await self._best_pools(update.message)

    async def cmd_fresh(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        await self._fresh_pools(update.message)

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        await update.message.reply_text(
            "👋 DLMM Position Monitor\n\n"
            f"Wallet: `{self.settings.wallet_address}`\n"
            f"Auto zap-out: {'DRY RUN' if self.settings.auto_zap_dry_run else 'LIVE'}\n"
            f"Zap-out target: SOL\n\n"
            "Use the 📌 buttons below the chat box, or tap 🔙 Back inside any report.\n"
            "Per-position TP/SL: 📊 Positions → tap a position's ⚙️ button.",
            reply_markup=self._menu_keyboard(),
        )

    async def cmd_menu(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        await update.message.reply_text(HOME_TEXT, reply_markup=self._home_keyboard())

    async def cmd_sniper(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        cfg = await self._sniper_config()
        await update.message.reply_text(
            self._sniper_text(cfg),
            reply_markup=self._sniper_keyboard(cfg),
            parse_mode="HTML",
        )

    async def cmd_positions(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        await self._do_positions(update.message, (context.args[0] if context.args else ""))

    async def cmd_refresh(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        await update.message.reply_text("Scanning now…")
        await self._do_refresh(update.message)

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        await self._emit(update.message, await self._status_text(), self._back_keyboard())

    async def cmd_tpsl(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        positions = await self._find_positions()
        if not positions:
            await self._emit(update.message, "No open positions found.", self._back_keyboard())
            return
        rows = [
            [_btn(f"🥢 {token_name(p.token_x)}/{token_name(p.token_y)}", f"ctrls:{p.position_address}")]
            for p in positions
        ]
        rows.append([_btn("🔙 Back", "nav:home")])
        await self._emit(update.message, "🎯 Choose a position:", InlineKeyboardMarkup(rows))

    async def cmd_zapout(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        if self.settings.auto_zap_dry_run:
            await self._emit(
                update.message,
                "🛟 Auto zap-out is in DRY RUN — no transaction is sent. "
                "To enable live execution set AUTO_ZAP_DRY_RUN=false in .env and restart.",
                self._back_keyboard(),
            )
            return
        query = (context.args[0] if context.args else "").lower()
        positions = await self._find_positions()
        picks = [p for p in positions if not query or query in p.pool_address.lower()]
        if not picks:
            await self._emit(update.message, "No positions matched.", self._back_keyboard())
            return
        await update.message.reply_text("Executing zap-out… (this moves funds)")
        for p in picks:
            plan = await self.executor.zap_out(p)
            status = "OK ✅" if plan.ok else f"FAILED ❌ {plan.error}"
            if plan.ok:
                from .pnl import record_close

                record_close(self.store, p)
                self._mark_user_closed(p.position_address)
            await update.message.reply_text(f"{token_name(p.token_x)}/{token_name(p.token_y)}: {status}")

    async def _open_label(self, pool_address: str) -> str:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=15) as h:
                meta = (
                    await h.get(
                        f"{self.settings.data_api_base}/pools/{pool_address}"
                    )
                ).json()
            tx = meta.get("token_x") or {}
            ty = meta.get("token_y") or {}
            return f"{tx.get('symbol') or tx.get('name','?')}/{ty.get('symbol') or '?'}"
        except Exception:
            return "pool"

    async def _open_start(self, query, context, addr: str) -> None:
        label = await self._open_label(addr)
        await query.message.reply_text(
            f"🔓 Open SOL-side position — <b>{label}</b>\n"
            "reply with how many <b>SOL</b> you want to commit:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[_btn("❌ Cancel", "open_cancel")]]),
        )
        context.user_data["open_setup"] = {"pool": addr}

    @staticmethod
    async def _scatter_away(target) -> None:
        """Dissolve the button away, then delete the message."""
        import asyncio

        from telegram import InlineKeyboardMarkup

        if hasattr(target, "message"):
            target = target.message
        for label in ("⚪", "·"):
            try:
                await target.edit_reply_markup(
                    InlineKeyboardMarkup([[_btn(label, "scatter_noop")]])
                )
            except Exception:  # noqa: BLE001
                break
            await asyncio.sleep(0.15)
        try:
            await target.edit_reply_markup(reply_markup=None)
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.1)
        try:
            await target.delete()
        except Exception:  # noqa: BLE001
            pass

    async def _open_set(self, context, data: dict) -> None:
        if context is not None:
            context.user_data["open_setup"] = data

    async def _open_strategy(self, query, strat: str, context) -> None:
        data = dict(context.user_data.get("open_setup") or {})
        data["strategy"] = strat
        context.user_data["open_setup"] = data
        rows = [
            [_btn("50", "bins:50"), _btn("70", "bins:70")],
            [_btn("🔙 Back", "nav:home")],
        ]
        await self._emit(
            query,
            f"🔓 Strategy: <b>{strat.title()}</b>\n\n"
            "Pick the number of <b>bins</b> below the current price "
            "(single position, Max = current price):",
            InlineKeyboardMarkup(rows),
            parse_mode="HTML",
        )

    async def _open_minpct(self, query, pct: int, context) -> None:
        await self._open_bins(query, int(pct), context)

    async def _open_bin_count(self, pool_address: str, pct: int) -> tuple[int, int]:
        return 0, 0

    async def _gmgn_audit(self, pool_address: str) -> str | None:
        if not self.gmgn.enabled:
            return None
        try:
            import httpx

            async with httpx.AsyncClient(timeout=10) as h:
                meta = (
                    await h.get(f"{self.settings.data_api_base}/pools/{pool_address}")
                ).json()
            mint = (meta.get("token_x") or {}).get("address", "")
            info = await self.gmgn.audit(mint)
            return self.gmgn.format_audit(mint, info)
        except Exception as exc:
            logger.warning("GMGN audit failed for %s: %s", pool_address, exc)
            return None

    async def _open_bins(self, query, bins: int, context) -> None:
        data = dict(context.user_data.get("open_setup") or {})
        data["bins"] = int(bins)
        context.user_data["open_setup"] = data
        label = await self._open_label(data.get("pool", ""))
        n_pos = (int(bins) + 69) // 70
        pos_note = (
            f"\n• Opens as: <b>{n_pos} position(s)</b>" if n_pos > 1 else ""
        )
        audit = await self._gmgn_audit(data.get("pool", ""))
        text = (
            f"🔓 Open SOL-side position\n"
            f"• Pool: <b>{label}</b>\n"
            f"• Amount: <b>{data.get('amount')} SOL</b>\n"
            f"• Strategy: <b>{(data.get('strategy') or '').title()}</b>\n"
            f"• Bins: <b>{bins}</b> below current (Max = current price){pos_note}\n\n"
        )
        if audit:
            text += audit + "\n\n"
        text += (
            "SOL-only one-sided bid — buys tokens as price drops, "
            "sells back to SOL as it rises.\n\n"
            "Confirm to execute (moves real funds):"
        )
        rows = [
            [_btn("✅ Confirm & Open", "open_confirm")],
            [_btn("Cancel", "open_cancel")],
            [_btn("🔙 Back", "nav:home")],
        ]
        await self._emit(query, text, InlineKeyboardMarkup(rows), parse_mode="HTML")

    async def _open_confirm(self, query, context) -> None:
        data = dict(context.user_data.get("open_setup") or {})
        if not data.get("pool") or not data.get("amount"):
            await self._emit(query, "Setup incomplete. Start from a pool alert again.", self._back_keyboard())
            return
        context.user_data.pop("open_setup", None)
        label = await self._open_label(data["pool"])
        prog = await query.message.reply_text(
            f"⚡ Opening {data.get('amount')} SOL in <b>{label}</b>…\n{progress_bar(4)}",
            parse_mode="HTML",
        )

        async def on_progress(pct: int, step: str) -> None:
            try:
                await prog.edit_text(
                    f"⚡ Opening {data.get('amount')} SOL in <b>{label}</b>…\n"
                    f"{progress_bar(pct)} <i>{step}</i>",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        try:
            res = await asyncio.wait_for(
                self.executor.open_position(
                    pool_address=data["pool"],
                    amount_sol=float(data["amount"]),
                    strategy=data.get("strategy", "spot"),
                    bins=int(data.get("bins", 50)),
                    on_progress=on_progress,
                ),
                timeout=240,
            )
        except asyncio.TimeoutError:
            await prog.edit_text(
                f"⚡ Opening {data.get('amount')} SOL in <b>{label}</b>…\n"
                f"<b>❌ Timed out while preparing position</b> (RPC slow / busy). "
                f"No funds were moved. Try again shortly.",
                parse_mode="HTML",
            )
            return
        if res.get("ok"):
            try:
                for addr in (res.get("positions") or [res.get("position")]):
                    if not addr:
                        continue
                    st = dict(self.store.positions_state().get(addr) or {})
                    st["strategy"] = data.get("strategy", "spot")
                    st["bins"] = int(data.get("bins", 50))
                    st["last_amount_sol"] = float(data["amount"])
                    self.store.set_position_state(addr, st)
            except Exception:
                logger.warning("could not persist open strategy", exc_info=True)
            text = (
                f"⚡ Opening {data.get('amount')} SOL in <b>{label}</b>…\n"
                f"{progress_bar(100)}\n\n"
                f"✅ <b>Position opened</b> — {label}" + (
                    f", bins {res['range'][0]}…{res['range'][1]}" if res.get("range") else ""
                )
            )
        else:
            text = (
                f"⚡ Opening {data.get('amount')} SOL in <b>{label}</b>…\n"
                f"{progress_bar(100)}\n\n"
                f"❌ <b>Open failed</b>:\n<code>{html_esc(res.get('error') or 'unknown')}</code>"
            )
        if res.get("ok"):
            addr = res.get("position")
            kb = InlineKeyboardMarkup(
                [
                    [_url_btn("🔗 Check position in Meteora", _meteora_pool_url(data["pool"]))],
                    [_btn("Set TP", f"tpsl:{addr}:tp"), _btn("Set SL", f"tpsl:{addr}:sl")],
                    [_btn("Set SL (Price)", f"tpsl:{addr}:slp"), _btn("🔁 Auto Rebalance", f"rebal:{addr}")],
                    [_btn("⚙️ All Controls", f"ctrls:{addr}")],
                    [_btn("🔙 Back", "nav:home")],
                ]
            )
        else:
            kb = self._back_keyboard()
        await prog.edit_text(text, parse_mode="HTML", reply_markup=kb)

    async def _open_cancel(self, query, context) -> None:
        context.user_data.pop("open_setup", None)
        await self._scatter_away(query.message)

    async def on_menu_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        if self._handle_wallet_text(
            update, context, (update.message.text or "").strip()
        ):
            return
        af_field = context.user_data.get("af_num")
        if af_field:
            context.user_data.pop("af_num", None)
            try:
                value = float(update.message.text.strip())
            except ValueError:
                await update.message.reply_text("That's not a number. Reply with a number:")
                context.user_data["af_num"] = af_field
                return
            cfg = await self._autofarm_config()
            if af_field == "max_positions":
                cfg["max_positions"] = max(1, int(value))
            else:
                cfg[af_field] = max(0.0, value)
            await self._autofarm_save(cfg)
            await update.message.reply_text(
                self._af_text(cfg),
                reply_markup=self._autofarm_keyboard(cfg),
                parse_mode="HTML",
            )
            return
        setup = context.user_data.get("open_setup")
        if setup and not setup.get("amount"):
            text = (update.message.text or "").strip()
            try:
                amount = float(text)
            except ValueError:
                await update.message.reply_text("That's not a number. Reply with SOL amount:")
                return
            if amount <= 0:
                await update.message.reply_text("Amount must be > 0. Reply with SOL amount:")
                return
            setup["amount"] = amount
            context.user_data["open_setup"] = setup
            label = await self._open_label(setup.get("pool", ""))
            rows = [
                [_btn("Spot", "strat:spot"), _btn("Curve", "strat:curve"), _btn("Bid-Ask", "strat:bidask")],
                [_btn("🔙 Back", "nav:home")],
            ]
            await update.message.reply_text(
                f"🔓 Open SOL-side position — <b>{label}</b>\n"
                f"Amount: <b>{amount} SOL</b>\nChoose strategy:",
                reply_markup=InlineKeyboardMarkup(rows),
                parse_mode="HTML",
            )
            return
        key = _normalize(update.message.text or "")
        handler_name = _MENU_HANDLERS.get(key)
        if handler_name is None:
            await update.message.reply_text(
                "I don't understand that. Use the 📌 menu buttons below or /start.",
                reply_markup=self._menu_keyboard(),
            )
            return
        handler = getattr(self, handler_name)
        await handler(update, context)

    async def on_callback_query(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update, context):
            return
        query = update.callback_query
        await query.answer()
        data = query.data or ""
        if data == "best_refresh":
            await self._best_pools(query)
            return
        if data == "fresh_refresh":
            await self._fresh_pools(query)
            return
        if data == "pnl_refresh":
            await self._pnl_menu(query)
            return
        if data.startswith("open:"):
            await self._open_start(query, context, data.split(":", 1)[1])
            return
        if data.startswith("strat:"):
            await self._open_strategy(query, data.split(":", 1)[1], context)
            return
        if data.startswith("minpct:"):
            await self._open_minpct(query, int(data.split(":", 1)[1]), context)
            return
        if data.startswith("bins:"):
            await self._open_bins(query, int(data.split(":", 1)[1]), context)
            return
        if data == "open_confirm":
            await self._open_confirm(query, context)
            return
        if data == "open_cancel":
            await self._open_cancel(query, context)
            return
        if data.startswith("af:num:"):
            await self._af_num(query, context, data.split(":", 2)[2])
            return
        if data.startswith("af:strategy:"):
            await self._af_strategy(query, data.split(":", 2)[2])
            return
        if data.startswith("af:bins:"):
            await self._af_bins(query, int(data.split(":", 2)[2]))
            return
        if data.startswith("af:gmgn:"):
            await self._af_gmgn(query, int(data.split(":", 2)[2]))
            return
        if data.startswith("af:tp:"):
            await self._af_tp(query, int(data.split(":", 2)[2]))
            return
        if data.startswith("af:sl:"):
            await self._af_sl(query, int(data.split(":", 2)[2]))
            return
        if data.startswith("af:src:"):
            await self._af_src(query, data.split(":", 2)[2])
            return
        if data == "af:rebal":
            await self._af_rebal(query)
            return
        if data == "af:enable":
            await self._af_enable(query)
            return
        if data == "af:pause":
            await self._af_pause(query)
            return
        if data.startswith("nav:"):
            await self._nav_action(query, data.split(":", 1)[1])
            return
        if data.startswith("wswitch:"):
            await self._wallet_switch(query, data.split(":", 1)[1])
            return
        if data.startswith("wdel:"):
            await self._wallet_remove(query, data.split(":", 1)[1])
            return
        if data.startswith("wren:"):
            await self._wallet_rename(query, data.split(":", 1)[1])
            return
        if data.startswith("wadd:start"):
            await self._wallet_add_start(query)
            return
        if data == "engine:toggle":
            await self._engine_toggle(query)
            return
        if data == "ai:toggle":
            await self._ai_toggle(query)
            return
        if data == "refresh":
            positions, _, total = await self.api.all_open_positions(
                self.settings.wallet_address
            )
            blocks = await self._positions_report(positions, total)
            await self._deliver_positions(query, blocks, positions)
            return
        if data.startswith("ctrls:"):
            await self._open_controls(query, data.split(":", 1)[1])
            return
        if data.startswith("tpsl:"):
            _, addr, side = data.split(":", 2)
            await self._open_pct_chooser(query, addr, side)
            return
        if data.startswith("rebal:"):
            await self._toggle_rebalance(query, data.split(":", 1)[1])
            return
        if data.startswith("setside:"):
            _, addr, side, pct = data.split(":", 3)
            await self._set_side(query, addr, side, float(pct))
            return
        if data.startswith("off:"):
            _, addr, side = data.split(":", 2)
            await self._turn_off(query, addr, side)
            return
        if data.startswith("snip:mode:"):
            await self._sniper_set(query, "mode", data.split(":", 2)[2])
            return
        if data.startswith("snip:buy:"):
            await self._sniper_set(query, "buy_sol", float(data.split(":", 2)[2]))
            return
        if data.startswith("snip:hold:"):
            await self._sniper_set(query, "hold_sec", int(data.split(":", 2)[2]))
            return
        if data == "snip:tpsl":
            await self._sniper_toggle_tpsl(query)
            return
        if data.startswith("snipbuy:"):
            mint = data.split(":", 1)[1]
            await self._sniper_buy(query, mint)
            return
        if data.startswith("snipsell:"):
            mint = data.split(":", 1)[1]
            await self._sniper_sell(query, mint)
            return
        if data.startswith("zapout:"):
            addr = data.split(":", 1)[1]
            positions = await self._find_positions()
            pos = next((p for p in positions if p.position_address == addr), None)
            if pos is None:
                await self._emit(query, "Position already closed or no longer found.", self._back_keyboard())
                return
            if self.settings.auto_zap_dry_run:
                await self._emit(
                    query,
                    "🛟 Dry-run: no transaction sent. Set AUTO_ZAP_DRY_RUN=false to enable live execution.",
                    self._back_keyboard(),
                )
                return
            prog = await update.effective_message.reply_text(
                f"⚡ Executing zap-out…\n\n{progress_bar(4)}"
            )

            async def on_progress(pct: int, label: str) -> None:
                try:
                    await prog.edit_text(
                        f"⚡ Executing zap-out…\n{progress_bar(pct)} <i>{label}</i>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

            plan = await self.executor.zap_out(pos, on_progress=on_progress)
            if plan.ok:
                from .pnl import record_close

                record_close(self.store, pos)
                self._mark_user_closed(pos.position_address)
                text = (
                    f"⚡ Executing zap-out…\n{progress_bar(100)}\n\n"
                    + self._zap_report_html(plan.facts)
                    + "\n\n✅ <b>Zap-out complete</b> — funds secured in SOL."
                )
                skip_note = next((s for s in plan.steps if "skip" in s.lower()), None)
                if skip_note:
                    text += f"\n\n⚠️ {skip_note}"
                await prog.edit_text(text, parse_mode="HTML", reply_markup=self._back_keyboard())
            else:
                await prog.edit_text(
                    f"⚡ Executing zap-out…\n{progress_bar(100)}\n\n❌ <b>Zap-out failed</b>:\n<code>{html_esc(plan.error or 'unknown')}</code>",
                    parse_mode="HTML",
                    reply_markup=self._back_keyboard(),
                )

    def build_application(self) -> Application:
        app = Application.builder().token(self.token).build()
        self._app = app
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("menu", self.cmd_menu))
        app.add_handler(CommandHandler("best", self.cmd_best))
        app.add_handler(CommandHandler("fresh", self.cmd_fresh))
        app.add_handler(CommandHandler("autofarm", self.cmd_autofarm))
        app.add_handler(CommandHandler("sniper", self.cmd_sniper))
        app.add_handler(CommandHandler("pnl", self.cmd_pnl))
        app.add_handler(CommandHandler("positions", self.cmd_positions))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("tpsl", self.cmd_tpsl))
        app.add_handler(CommandHandler("zapout", self.cmd_zapout))
        app.add_handler(CommandHandler("refresh", self.cmd_refresh))
        app.add_handler(CallbackQueryHandler(self.on_callback_query))
        app.add_handler(
            MessageHandler(
                filters.TEXT & ~filters.COMMAND,
                self.on_menu_text,
            )
        )
        return app
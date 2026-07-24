"""Bot Telegram — contrôle mobile + notifications de trades.

Commandes :
  /start  — aide
  /id     — affiche ton chat id (à mettre dans .env)
  /status — état du bot, équité, positions
  /pairs  — liste des paires et leur état
  /on BTCUSDT  — active une paire
  /off BTCUSDT — désactive une paire
  /pnl    — P&L réalisé + stats
  /trades — 5 derniers trades
  /pause /resume — met en pause / relance le moteur
"""
import asyncio
import logging
from datetime import datetime

from telegram import BotCommand, Update
from telegram.ext import Application, CommandHandler, ContextTypes

from ..core.engine import TradingEngine

log = logging.getLogger("telegram")

HELP = (
    "🤖 *Coinstore Trading Bot*\n\n"
    "/report — 📈 bilan d'évolution complet\n"
    "/status — état du bot et positions\n"
    "/mm — market making : quotes, inventaire, P&L\n"
    "/account — compte Coinstore réel (soldes + ordres)\n"
    "/pairs — paires et leur état\n"
    "/on SYMBOL — activer une paire\n"
    "/off SYMBOL — désactiver une paire\n"
    "/pnl — profits et pertes\n"
    "/trades — derniers trades\n"
    "/pause — mettre en pause (retire les quotes MM)\n"
    "/resume — relancer\n"
    "/id — ton chat id"
)

# Menu de commandes affiché dans l'interface Telegram (bouton "/")
COMMANDS = [
    ("report", "📈 Bilan d'évolution complet"),
    ("status", "État du bot et positions"),
    ("mm", "Market making : quotes et P&L"),
    ("account", "Compte Coinstore réel"),
    ("pairs", "Paires et leur état"),
    ("on", "Activer une paire (ex: /on SAFUSDT)"),
    ("off", "Désactiver une paire"),
    ("pnl", "Profits et pertes"),
    ("trades", "Derniers trades"),
    ("pause", "Mettre en pause"),
    ("resume", "Relancer"),
    ("id", "Afficher ton chat id"),
]


class TelegramBot:
    def __init__(self, engine: TradingEngine, token: str, chat_id: str, mm=None):
        self.engine = engine
        self.mm = mm
        self.chat_id = chat_id.strip()
        self.app = Application.builder().token(token).build()
        for cmd, fn in [
            ("start", self.cmd_start), ("help", self.cmd_start), ("id", self.cmd_id),
            ("status", self.cmd_status), ("account", self.cmd_account),
            ("mm", self.cmd_mm), ("pairs", self.cmd_pairs),
            ("on", self.cmd_on), ("off", self.cmd_off), ("pnl", self.cmd_pnl),
            ("trades", self.cmd_trades), ("pause", self.cmd_pause),
            ("resume", self.cmd_resume), ("report", self.cmd_report),
        ]:
            self.app.add_handler(CommandHandler(cmd, fn))
        engine.notifiers.append(self.notify)

    # ------------------------------------------------------------------
    async def run(self) -> None:
        await self.app.initialize()
        # Enregistre le menu de commandes (bouton "/" dans Telegram)
        await self.app.bot.set_my_commands([BotCommand(c, d) for c, d in COMMANDS])
        await self.app.start()
        await self.app.updater.start_polling()
        log.info("Bot Telegram démarré")
        report_task = asyncio.create_task(self._report_loop())
        try:
            await asyncio.Event().wait()  # tourne indéfiniment
        finally:
            report_task.cancel()
            await self.app.updater.stop()
            await self.app.stop()
            await self.app.shutdown()

    async def _report_loop(self) -> None:
        """Envoie automatiquement le bilan d'évolution toutes les N heures."""
        while True:
            hours = self.engine.cfg.telegram_report_hours
            if hours <= 0 or not self.chat_id:
                await asyncio.sleep(300)  # revérifie la config plus tard
                continue
            await asyncio.sleep(hours * 3600)
            try:
                await self.notify(self._build_report())
            except Exception:
                log.warning("Échec de l'envoi du rapport périodique", exc_info=True)

    async def notify(self, msg: str) -> None:
        if self.chat_id:
            await self.app.bot.send_message(self.chat_id, msg, parse_mode="Markdown")

    # ------------------------------------------------------------------
    def _authorized(self, update: Update) -> bool:
        """Si TELEGRAM_CHAT_ID est défini, seul ce chat peut contrôler le bot."""
        if not self.chat_id:
            return True
        return str(update.effective_chat.id) == self.chat_id

    async def cmd_start(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(HELP, parse_mode="Markdown")

    async def cmd_id(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(
            f"Ton chat id : `{update.effective_chat.id}`\n"
            "Mets-le dans .env → TELEGRAM_CHAT_ID pour recevoir les notifications.",
            parse_mode="Markdown",
        )

    async def cmd_status(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        s = self.engine.status()
        lines = [
            f"🤖 Mode *{s['mode']}*" + (" ⏸ EN PAUSE" if s["paused"] else " ▶️ actif"),
            f"Équité : *{s['equity']:.2f} USDT* (départ {s['initial_balance']:.2f})",
            f"Solde libre : {s['usdt']:.2f} USDT",
            f"P&L réalisé : {s['realized_pnl']:+.2f} USDT",
        ]
        if s["positions"]:
            lines.append("\n*Positions :*")
            for p in s["positions"]:
                pnl = p["unrealized_pnl"]
                pct = p["change_pct"]
                lines.append(
                    f"• {p['symbol']} — entrée {p['entry_price']:g}, "
                    f"latent {pnl:+.2f} $ ({pct:+.1f}%)" if pnl is not None
                    else f"• {p['symbol']} — entrée {p['entry_price']:g}"
                )
        else:
            lines.append("Aucune position ouverte")
        if s["last_tick"]:
            lines.append(f"\nDernière analyse : {datetime.fromtimestamp(s['last_tick']):%H:%M:%S}")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_account(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        if not self.engine.cfg.api_key:
            await update.message.reply_text("⚪️ Clés API non configurées dans .env")
            return
        try:
            a = await self.engine.client.account_overview(self.engine.prices)
        except Exception as e:
            await update.message.reply_text(f"⚠️ Erreur API : {e}")
            return
        lines = [f"💼 *Compte Coinstore* — ~{a['total_value_usdt']:.2f} USDT\n", "*Soldes :*"]
        for h in a["holdings"]:
            frozen = f" (gelé {h['frozen']:g})" if h["frozen"] > 0 else ""
            value = f" ≈ {h['value_usdt']:.2f} $" if h["value_usdt"] is not None else ""
            lines.append(f"• {h['currency']} : {h['available']:g}{frozen}{value}")
        if a["open_orders"]:
            lines.append("\n*Ordres en attente :*")
            for o in a["open_orders"]:
                lines.append(
                    f"• {o['side']} {o['symbol']} — {o['qty']:g} @ {o['price']:g} "
                    f"(id {o['ordId']})"
                )
        else:
            lines.append("\nAucun ordre en attente")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

    def _build_report(self) -> str:
        """Bilan d'évolution : équité, P&L du jour et global, positions, signaux, MM."""
        s = self.engine.status()
        day_start = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        day = self.engine.journal.stats_since(day_start)

        evolution = s["equity"] - s["initial_balance"]
        evolution_pct = evolution / s["initial_balance"] * 100 if s["initial_balance"] else 0
        arrow = "📈" if evolution >= 0 else "📉"

        lines = [
            f"{arrow} *Bilan — {datetime.now():%d/%m %H:%M}* "
            f"(mode {s['mode']}{' ⏸' if s['paused'] else ''})",
            "",
            f"💰 Équité : *{s['equity']:.2f} USDT* "
            f"({evolution:+.2f} $ / {evolution_pct:+.1f}% depuis le départ)",
            f"🪙 USDT libre : {s['usdt']:.2f}",
            "",
            f"*Aujourd'hui* : {day['n'] or 0} trade(s) — "
            f"✅ {day['wins'] or 0} / ❌ {day['losses'] or 0} — "
            f"P&L {day['pnl'] or 0:+.2f} $",
            f"*Global* : P&L réalisé {s['realized_pnl']:+.2f} $ "
            f"(✅ {s['wins']} / ❌ {s['losses']})",
        ]

        if s["positions"]:
            lines.append("\n*Positions ouvertes :*")
            for p in s["positions"]:
                pnl = p["unrealized_pnl"]
                if pnl is not None:
                    lines.append(f"• {p['symbol']} — latent {pnl:+.2f} $ ({p['change_pct']:+.1f}%)")
                else:
                    lines.append(f"• {p['symbol']} — entrée {p['entry_price']:g}")
        else:
            lines.append("\nAucune position ouverte")

        if s["signals"]:
            lines.append("\n*Derniers signaux :*")
            for sym, g in s["signals"].items():
                icon = {"BUY": "🟢", "SELL": "🔴"}.get(g["action"], "⚪️")
                lines.append(f"• {icon} {sym} : {g['action']} — RSI {g['rsi']:.0f} @ {g['price']:g}")

        if self.mm is not None:
            m = self.mm.status()
            lines.append("\n*Market making :*")
            if m.get("halted"):
                lines.append(f"🛑 arrêté : {m['halted']}")
            for sym, p in m.get("pairs", {}).items():
                lines.append(
                    f"• {sym} — P&L jour {p['day_pnl']:+.4f} $, "
                    f"total {p['total_pnl']:+.4f} $, {p['fills_today']} fill(s)"
                )

        if s.get("last_error"):
            lines.append(f"\n⚠️ Dernière erreur : {s['last_error']}")
        return "\n".join(lines)

    async def cmd_report(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        await update.message.reply_text(self._build_report(), parse_mode="Markdown")

    async def cmd_mm(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        if self.mm is None:
            await update.message.reply_text(
                "⚪️ Market making désactivé (market_making.enabled dans config.yaml)"
            )
            return
        s = self.mm.status()
        header = "📈 *Market Making*"
        if s["halted"]:
            header += f"\n🛑 ARRÊTÉ : {s['halted']}"
        elif s["paused"]:
            header += " — ⏸ en pause"
        lines = [header]
        for sym, p in s["pairs"].items():
            lines.append(
                f"\n*{sym}* — mid {p['mid']:g}"
                + (" ⚡️pause volatilité" if p["vol_paused"] else "")
            )
            lines.append(
                f"Inventaire : {p['base_qty']:g} ({p['inventory_pct']:.0f}%) "
                f"+ {p['usdt']:.2f} USDT"
            )
            lines.append(
                f"P&L jour : {p['day_pnl']:+.4f} $ — total : {p['total_pnl']:+.4f} $ "
                f"— fills aujourd'hui : {p['fills_today']}"
            )
            if p["quotes"]:
                lines.append("Quotes :")
                for q in p["quotes"]:
                    icon = "🟢" if q["side"] == "BUY" else "🔵"
                    lines.append(f"  {icon} {q['side']} {q['qty']:g} @ {q['price']:g}")
            else:
                lines.append("Aucune quote posée")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_pairs(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        pairs = self.engine.cfg.pairs
        lines = [f"{'🟢' if on else '⚪️'} {sym}" for sym, on in pairs.items()]
        lines.append("\nActiver : /on SYMBOL — Désactiver : /off SYMBOL")
        await update.message.reply_text("\n".join(lines))

    async def _toggle(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, active: bool) -> None:
        if not self._authorized(update):
            return
        if not ctx.args:
            await update.message.reply_text("Usage : /on BTCUSDT ou /off BTCUSDT")
            return
        symbol = ctx.args[0].upper()
        if symbol not in self.engine.cfg.pairs:
            await update.message.reply_text(
                f"Paire inconnue : {symbol}. Ajoute-la d'abord via le dashboard web."
            )
            return
        self.engine.cfg.set_pair(symbol, active)
        await update.message.reply_text(
            f"{'🟢' if active else '⚪️'} {symbol} {'activée' if active else 'désactivée'}"
        )

    async def cmd_on(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._toggle(update, ctx, True)

    async def cmd_off(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._toggle(update, ctx, False)

    async def cmd_pnl(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        s = self.engine.journal.stats()
        total = (s["wins"] or 0) + (s["losses"] or 0)
        winrate = (s["wins"] or 0) / total * 100 if total else 0
        await update.message.reply_text(
            f"📊 *P&L réalisé : {(s['pnl'] or 0):+.2f} USDT*\n"
            f"Trades clôturés : {total} — gagnés {s['wins'] or 0}, perdus {s['losses'] or 0}\n"
            f"Taux de réussite : {winrate:.0f}%",
            parse_mode="Markdown",
        )

    async def cmd_trades(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        trades = self.engine.journal.recent(5)
        if not trades:
            await update.message.reply_text("Aucun trade pour le moment.")
            return
        lines = []
        for t in trades:
            when = datetime.fromtimestamp(t["ts"]).strftime("%d/%m %H:%M")
            pnl = f" → {t['pnl']:+.2f} $" if t["pnl"] is not None else ""
            lines.append(f"{'🟢' if t['side'] == 'BUY' else '🔴'} {when} {t['side']} "
                         f"{t['symbol']} {t['amount_usdt']:.2f} $ @ {t['price']:g}{pnl}")
        await update.message.reply_text("\n".join(lines))

    async def cmd_pause(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        self.engine.paused = True
        if self.mm is not None:
            await self.mm.pause()  # retire aussi les quotes du carnet
        await update.message.reply_text("⏸ Bot mis en pause. /resume pour relancer.")

    async def cmd_resume(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        self.engine.paused = False
        if self.mm is not None:
            await self.mm.resume()
        await update.message.reply_text("▶️ Bot relancé.")

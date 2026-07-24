"""Moteur de trading — boucle principale.

À chaque tick :
  1. Récupère les prix de toutes les paires (1 seul appel API)
  2. Vérifie les stop-loss / take-profit des positions ouvertes
  3. Analyse chaque paire active (klines → indicateurs → signal)
  4. Exécute les ordres (paper ou live), journalise et notifie
"""
import asyncio
import logging
import time

from ..config import Config
from ..exchange.coinstore import CoinstoreClient
from ..exchange.paper import PaperBroker
from ..strategy.signals import compute_signal
from .journal import Journal
from .risk import RiskManager

log = logging.getLogger("engine")


class TradingEngine:
    def __init__(self, cfg: Config, client: CoinstoreClient,
                 broker: PaperBroker, journal: Journal):
        self.cfg = cfg
        self.client = client
        self.broker = broker
        self.journal = journal
        self.risk = RiskManager(cfg.risk)
        self.paused = False
        self.prices: dict[str, float] = {}
        self.last_signals: dict[str, dict] = {}
        self.last_tick: int | None = None
        self.last_error: str | None = None
        self.notifiers: list = []  # coroutines async (msg: str) -> None

    # ------------------------------------------------------------------
    async def run(self) -> None:
        log.info("Moteur démarré — mode %s, paires actives: %s",
                 self.cfg.mode, ", ".join(self.cfg.active_pairs) or "aucune")
        await self.notify(
            f"🤖 Bot démarré en mode *{self.cfg.mode}* — "
            f"paires actives : {', '.join(self.cfg.active_pairs) or 'aucune'}"
        )
        while True:
            try:
                if not self.paused:
                    await self.tick()
                self.last_error = None
            except Exception as e:  # le bot ne doit jamais mourir sur une erreur
                self.last_error = str(e)
                log.exception("Erreur pendant le tick")
            await asyncio.sleep(self.cfg.poll_seconds)

    async def tick(self) -> None:
        self.cfg.reload()  # prend en compte les toggles faits via web/telegram
        strat = self.cfg.strategy

        tickers = await self.client.tickers()
        self.prices = {
            s: float(t["close"]) for s, t in tickers.items() if t.get("close")
        }
        self.last_tick = int(time.time())

        # 1) Stop-loss / take-profit sur les positions ouvertes (même si paire désactivée)
        for symbol in list(self.broker.positions.keys()):
            price = self.prices.get(symbol)
            if not price:
                continue
            pos = self.broker.positions[symbol]
            exit_reason = self.risk.check_exit(pos, price)
            if exit_reason:
                await self._close(symbol, price, exit_reason)

        # 2) Analyse des paires actives
        for symbol in self.cfg.active_pairs:
            try:
                klines = await self.client.klines(
                    symbol,
                    period=strat.get("timeframe", "5min"),
                    size=int(strat.get("klines_size", 150)),
                )
                sig = compute_signal(klines, strat)
                if sig is None:
                    continue
                self.last_signals[symbol] = {
                    "action": sig.action, "reason": sig.reason,
                    "price": sig.price, "rsi": sig.rsi, "ts": self.last_tick,
                }

                has_position = symbol in self.broker.positions
                if sig.action == "BUY" and not has_position:
                    if len(self.broker.positions) >= self.risk.max_open_positions:
                        continue
                    equity = self.broker.equity(self.prices)
                    amount = self.risk.position_size(equity, self.broker.usdt)
                    if amount > 0:
                        await self._open(symbol, amount, sig.price, sig.reason,
                                         atr=sig.atr)
                elif sig.action == "SELL" and has_position:
                    await self._close(symbol, sig.price, sig.reason)
            except Exception as e:
                log.warning("Erreur sur %s: %s", symbol, e)

    # ------------------------------------------------------------------
    async def _open(self, symbol: str, amount_usdt: float, price: float, reason: str,
                    atr: float = 0.0) -> None:
        if self.cfg.mode == "live":
            await self.client.place_market_buy(symbol, amount_usdt)
        result = self.broker.buy(symbol, amount_usdt, price)
        # volatilité à l'entrée + plus haut atteint, pour les sorties dynamiques
        pos = self.broker.positions.get(symbol)
        if pos is not None:
            pos["atr"] = atr
            pos["high"] = max(float(pos.get("high", 0.0)), price)
        self.journal.record(
            symbol, "BUY", price, result["qty"], amount_usdt,
            result["fee"], self.cfg.mode, reason,
        )
        log.info("BUY %s — %.2f USDT @ %s (%s)", symbol, amount_usdt, price, reason)
        await self.notify(
            f"🟢 *ACHAT* {symbol}\n"
            f"Montant : {amount_usdt:.2f} USDT @ {price:g}\n"
            f"Raison : {reason}\n"
            f"Mode : {self.cfg.mode}"
        )

    async def _close(self, symbol: str, price: float, reason: str) -> None:
        pos = self.broker.positions.get(symbol)
        if not pos:
            return
        if self.cfg.mode == "live":
            await self.client.place_market_sell(symbol, pos["qty"])
        result = self.broker.sell(symbol, price)
        self.journal.record(
            symbol, "SELL", price, result["qty"], result["amount_usdt"],
            result["fee"], self.cfg.mode, reason, pnl=result["pnl"],
        )
        emoji = "✅" if result["pnl"] >= 0 else "🔴"
        log.info("SELL %s — P&L %+.2f USDT (%s)", symbol, result["pnl"], reason)
        await self.notify(
            f"{emoji} *VENTE* {symbol}\n"
            f"Prix : {price:g} (entrée {result['entry_price']:g})\n"
            f"P&L : {result['pnl']:+.2f} USDT\n"
            f"Raison : {reason}\n"
            f"Solde USDT : {self.broker.usdt:.2f}"
        )

    # ------------------------------------------------------------------
    async def notify(self, msg: str) -> None:
        for fn in self.notifiers:
            try:
                await fn(msg)
            except Exception:
                log.warning("Échec d'une notification", exc_info=True)

    def status(self) -> dict:
        positions = []
        for sym, pos in self.broker.positions.items():
            px = self.prices.get(sym)
            unrealized = (px - pos["entry_price"]) * pos["qty"] if px else None
            positions.append({
                "symbol": sym,
                "qty": pos["qty"],
                "entry_price": pos["entry_price"],
                "current_price": px,
                "unrealized_pnl": unrealized,
                "change_pct": ((px / pos["entry_price"]) - 1) * 100 if px else None,
            })
        stats = self.journal.stats()
        return {
            "mode": self.cfg.mode,
            "paused": self.paused,
            "usdt": self.broker.usdt,
            "equity": self.broker.equity(self.prices),
            "initial_balance": self.cfg.initial_balance,
            "realized_pnl": stats["pnl"] or 0.0,
            "wins": stats["wins"] or 0,
            "losses": stats["losses"] or 0,
            "positions": positions,
            "pairs": self.cfg.pairs,
            "signals": self.last_signals,
            "last_tick": self.last_tick,
            "last_error": self.last_error,
            "poll_seconds": self.cfg.poll_seconds,
        }

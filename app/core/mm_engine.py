"""Moteur de market making — place et maintient des quotes bid/ask.

À chaque cycle (refresh_seconds, ~15 s) et par paire :
  1. Lit le carnet d'ordres → mid price
  2. Garde-fous : perte journalière max, pause volatilité, inventaire
  3. Détecte les fills (réels en live, simulés en paper), les journalise
  4. Requote si le prix a bougé au-delà du seuil (cancel/replace)

Le capital MM est un budget dédié (capital_usdt par paire), suivi dans
data/mm_state.json — indépendant du broker de la stratégie EMA/RSI.
En live, le compte doit réellement détenir l'USDT et le SAF correspondants.
"""
import asyncio
import json
import logging
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from ..config import Config
from ..exchange.coinstore import CoinstoreClient
from ..strategy.market_maker import MMParams, Quote, compute_quotes, inventory_ratio
from .journal import Journal

log = logging.getLogger("mm")


class MMBook:
    """Inventaire et P&L du market making d'une paire (persisté sur disque)."""

    def __init__(self, symbol: str, state: dict):
        self.symbol = symbol
        self.usdt = float(state.get("usdt", 0.0))
        self.base_qty = float(state.get("base_qty", 0.0))
        self.avg_cost = float(state.get("avg_cost", 0.0))
        self.initial_capital = float(state.get("initial_capital", 0.0))
        self.day = state.get("day", "")
        self.day_start_equity = float(state.get("day_start_equity", 0.0))
        self.fills_today = int(state.get("fills_today", 0))

    def to_dict(self) -> dict:
        return {
            "usdt": self.usdt, "base_qty": self.base_qty,
            "avg_cost": self.avg_cost, "initial_capital": self.initial_capital,
            "day": self.day, "day_start_equity": self.day_start_equity,
            "fills_today": self.fills_today,
        }

    def equity(self, mid: float) -> float:
        return self.usdt + self.base_qty * mid

    def roll_day(self, mid: float) -> None:
        """Nouveau jour UTC → réinitialise la référence de perte journalière."""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.day != today:
            self.day = today
            self.day_start_equity = self.equity(mid)
            self.fills_today = 0

    def apply_fill(self, side: str, price: float, qty: float, fee_pct: float) -> dict:
        """Applique un fill à l'inventaire. Retourne {fee, pnl} (pnl sur SELL)."""
        pnl = None
        if side == "BUY":
            cost = qty * price
            fee = cost * fee_pct
            new_qty = self.base_qty + qty
            self.avg_cost = (
                (self.base_qty * self.avg_cost + cost + fee) / new_qty
                if new_qty > 0 else 0.0
            )
            self.usdt -= cost + fee
            self.base_qty = new_qty
        else:  # SELL
            proceeds = qty * price
            fee = proceeds * fee_pct
            self.usdt += proceeds - fee
            self.base_qty -= qty
            pnl = (price - self.avg_cost) * qty - fee
            if self.base_qty <= 0:
                self.base_qty = max(0.0, self.base_qty)
                self.avg_cost = 0.0
        self.fills_today += 1
        return {"fee": fee, "pnl": pnl}


class MMEngine:
    def __init__(self, cfg: Config, client: CoinstoreClient,
                 journal: Journal, state_path: Path):
        self.cfg = cfg
        self.client = client
        self.journal = journal
        self.state_path = state_path
        self.paused = False
        self.halt_reason: str | None = None      # perte max atteinte → arrêt
        self.last_error: str | None = None
        self.notifiers: list = []                # partagé avec TradingEngine

        self.books: dict[str, MMBook] = {}
        # ordres actuellement placés: {symbol: [{ordId, side, price, qty, level, filled}]}
        self.open_quotes: dict[str, list[dict]] = {}
        self.quote_center: dict[str, float] = {}   # mid utilisé au dernier quote
        self.mids: dict[str, float] = {}
        self.price_hist: dict[str, deque] = {}     # (ts, mid) pour la volatilité
        self.vol_paused: dict[str, bool] = {}
        self._halt_day: str = ""
        self._paper_seq = 0
        self._load_state()

    # ------------------------------------------------------------------
    # Boucle principale
    # ------------------------------------------------------------------
    async def run(self) -> None:
        symbols = list(self.cfg.mm_pairs)
        log.info("Market maker démarré — paires: %s", ", ".join(symbols) or "aucune")
        if self.cfg.mode == "live":
            for symbol in symbols:
                try:  # repart d'un carnet propre après un redémarrage
                    await self.client.cancel_all(symbol)
                except Exception as e:
                    log.warning("cancel_all %s au démarrage: %s", symbol, e)
        while True:
            try:
                # l'arrêt "perte max" se lève automatiquement le jour UTC suivant
                today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                if self.halt_reason and self._halt_day and today != self._halt_day:
                    await self.resume()
                    await self.notify("🌅 Nouveau jour UTC — market making relancé.")
                if not self.paused and not self.halt_reason:
                    self.cfg.reload()
                    for symbol in self.cfg.mm_pairs:
                        await self.tick_pair(symbol)
                self.last_error = None
            except Exception as e:  # jamais mourir sur une erreur
                self.last_error = str(e)
                log.exception("Erreur pendant le cycle MM")
            await asyncio.sleep(self.cfg.mm_refresh_seconds)

    async def tick_pair(self, symbol: str) -> None:
        raw = self.cfg.mm_pairs.get(symbol) or {}
        params = MMParams.from_cfg(raw)
        fee_pct = float(raw.get("maker_fee_pct", self.cfg.risk.get("trade_fee_pct", 0.002)))

        book_data = await self.client.depth(symbol, size=5)
        mid = self._mid(book_data, own=self.open_quotes.get(symbol, []))
        if mid is None:  # carnet vide → dernier prix connu
            mid = await self.client.latest_price(symbol)
        self.mids[symbol] = mid

        book = self._book(symbol, raw, mid)
        book.roll_day(mid)

        # --- garde-fou 1 : perte journalière max --------------------------
        max_loss = float(raw.get("max_daily_loss_usdt", 0))
        day_pnl = book.equity(mid) - book.day_start_equity
        if max_loss > 0 and day_pnl <= -max_loss:
            await self._halt(symbol, day_pnl, max_loss)
            return

        # --- garde-fou 2 : pause volatilité -------------------------------
        if await self._volatility_guard(symbol, mid, raw):
            self._save_state()
            return

        # --- fills depuis le dernier cycle --------------------------------
        filled = await self._detect_fills(symbol, book, book_data, fee_pct)

        # --- requote si nécessaire ----------------------------------------
        threshold = float(raw.get("requote_threshold_pct", 0.002))
        center = self.quote_center.get(symbol)
        drifted = center is None or abs(mid - center) / center > threshold
        if filled or drifted or not self.open_quotes.get(symbol):
            await self._requote(symbol, book, mid, params)
        self._save_state()

    # ------------------------------------------------------------------
    # Quoting
    # ------------------------------------------------------------------
    async def _requote(self, symbol: str, book: MMBook, mid: float, params: MMParams) -> None:
        await self._cancel_quotes(symbol, book)
        quotes = compute_quotes(mid, book.base_qty, book.usdt, params)
        placed = []
        for q in quotes:
            try:
                ord_id = await self._place(symbol, q)
                placed.append({
                    "ordId": ord_id, "side": q.side, "price": q.price,
                    "qty": q.qty, "level": q.level, "filled": 0.0,
                })
            except Exception as e:
                log.warning("Placement %s %s@%s: %s", q.side, symbol, q.price, e)
        self.open_quotes[symbol] = placed
        self.quote_center[symbol] = mid
        if placed:
            log.info("%s — %d quotes autour de %.6g (inventaire %.0f%%)",
                     symbol, len(placed), mid,
                     inventory_ratio(book.base_qty, book.usdt, mid) * 100)

    async def _place(self, symbol: str, q: Quote) -> int:
        if self.cfg.mode == "live":
            return await self.client.place_limit_order(symbol, q.side, q.price, q.qty)
        self._paper_seq -= 1   # ids négatifs en simulation
        return self._paper_seq

    async def _cancel_quotes(self, symbol: str, book: MMBook) -> None:
        """Annule les quotes en récupérant les éventuels fills de dernière seconde."""
        for o in self.open_quotes.get(symbol, []):
            if self.cfg.mode != "live":
                continue
            try:
                await self.client.cancel_order(symbol, o["ordId"])
            except Exception:
                pass  # déjà exécuté ou annulé
            try:
                info = await self.client.order_info(o["ordId"])
                delta = info["filled_qty"] - o["filled"]
                if delta > 0:
                    price = info["avg_price"] or o["price"]
                    await self._record_fill(symbol, book, o, price, delta)
            except Exception as e:
                log.warning("order_info %s: %s", o["ordId"], e)
        self.open_quotes[symbol] = []

    # ------------------------------------------------------------------
    # Détection des fills
    # ------------------------------------------------------------------
    async def _detect_fills(self, symbol: str, book: MMBook,
                            depth: dict, fee_pct: float) -> bool:
        orders = self.open_quotes.get(symbol, [])
        if not orders:
            return False
        if self.cfg.mode == "live":
            return await self._detect_fills_live(symbol, book, orders)
        return await self._detect_fills_paper(symbol, book, orders, depth, fee_pct)

    async def _detect_fills_live(self, symbol: str, book: MMBook, orders: list) -> bool:
        """Compare nos ordres suivis aux ordres encore actifs sur l'exchange."""
        active = {int(o.get("ordId") or o.get("orderId") or 0): o
                  for o in await self.client.active_orders(symbol)}
        filled_any = False
        remaining = []
        for o in orders:
            live = active.get(o["ordId"])
            if live is not None:  # toujours ouvert — fill partiel éventuel
                cum = float(live.get("cumQty") or 0)
                delta = cum - o["filled"]
                if delta > 0:
                    await self._record_fill(symbol, book, o, o["price"], delta)
                    o["filled"] = cum
                    filled_any = True
                remaining.append(o)
                continue
            # disparu du carnet → exécuté (ou annulé) : état final via order_info
            try:
                info = await self.client.order_info(o["ordId"])
                delta = info["filled_qty"] - o["filled"]
                if delta > 0:
                    price = info["avg_price"] or o["price"]
                    await self._record_fill(symbol, book, o, price, delta)
                    filled_any = True
            except Exception as e:
                log.warning("order_info %s: %s", o["ordId"], e)
        self.open_quotes[symbol] = remaining
        return filled_any

    async def _detect_fills_paper(self, symbol: str, book: MMBook, orders: list,
                                  depth: dict, fee_pct: float) -> bool:
        """Simulation : un ordre est réputé exécuté si le marché a traversé son prix."""
        last = self.mids.get(symbol, 0.0)
        best_bid = depth["bids"][0][0] if depth["bids"] else None
        best_ask = depth["asks"][0][0] if depth["asks"] else None
        filled_any = False
        remaining = []
        for o in orders:
            hit = (
                o["side"] == "BUY" and (
                    last <= o["price"] or (best_ask is not None and best_ask <= o["price"]))
            ) or (
                o["side"] == "SELL" and (
                    last >= o["price"] or (best_bid is not None and best_bid >= o["price"]))
            )
            if hit:
                await self._record_fill(symbol, book, o, o["price"], o["qty"], fee_pct)
                filled_any = True
            else:
                remaining.append(o)
        self.open_quotes[symbol] = remaining
        return filled_any

    async def _record_fill(self, symbol: str, book: MMBook, order: dict,
                           price: float, qty: float, fee_pct: float | None = None) -> None:
        if fee_pct is None:
            raw = self.cfg.mm_pairs.get(symbol) or {}
            fee_pct = float(raw.get("maker_fee_pct", self.cfg.risk.get("trade_fee_pct", 0.002)))
        result = book.apply_fill(order["side"], price, qty, fee_pct)
        self.journal.record(
            symbol, order["side"], price, qty, qty * price, result["fee"],
            self.cfg.mode, f"MM niveau {order['level']}", pnl=result["pnl"],
        )
        pnl_txt = f" — P&L {result['pnl']:+.4f} $" if result["pnl"] is not None else ""
        log.info("Fill MM %s %s %.6g @ %.6g%s", order["side"], symbol, qty, price, pnl_txt)
        await self.notify(
            f"{'🟢' if order['side'] == 'BUY' else '🔵'} *Fill MM* {order['side']} {symbol}\n"
            f"{qty:g} @ {price:g}{pnl_txt}\n"
            f"Inventaire : {book.base_qty:g} SAF + {book.usdt:.2f} USDT"
        )

    # ------------------------------------------------------------------
    # Garde-fous
    # ------------------------------------------------------------------
    async def _halt(self, symbol: str, day_pnl: float, max_loss: float) -> None:
        self.halt_reason = (
            f"perte journalière {day_pnl:+.2f} USDT ≤ -{max_loss:.2f} sur {symbol}"
        )
        self._halt_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        await self._cancel_all_quotes()
        log.warning("MM arrêté : %s", self.halt_reason)
        await self.notify(
            f"🛑 *Market making arrêté* — {self.halt_reason}\n"
            f"Reprise manuelle : /resume (ou dashboard). "
            f"La limite se réinitialise à minuit UTC."
        )

    async def _volatility_guard(self, symbol: str, mid: float, raw: dict) -> bool:
        """True si le quoting doit rester suspendu pour cause de volatilité."""
        window = int(raw.get("volatility_window_s", 300))
        limit = float(raw.get("volatility_pause_pct", 0.03))
        hist = self.price_hist.setdefault(symbol, deque())
        now = time.time()
        hist.append((now, mid))
        while hist and hist[0][0] < now - window:
            hist.popleft()
        prices = [p for _, p in hist]
        moved = (max(prices) - min(prices)) / min(prices) if min(prices) > 0 else 0.0

        if moved > limit:
            if not self.vol_paused.get(symbol):
                self.vol_paused[symbol] = True
                book = self.books.get(symbol)
                if book:
                    await self._cancel_quotes(symbol, book)
                log.warning("%s — pause volatilité (%.2f%% sur %ds)", symbol, moved * 100, window)
                await self.notify(
                    f"⚡️ *Pause volatilité* {symbol} — le prix a bougé de "
                    f"{moved * 100:.1f}% en {window}s. Quotes retirées, reprise auto au calme."
                )
            return True
        if self.vol_paused.get(symbol):
            self.vol_paused[symbol] = False
            log.info("%s — volatilité retombée, reprise du quoting", symbol)
            await self.notify(f"✅ {symbol} — volatilité retombée, reprise du market making.")
        return False

    async def _cancel_all_quotes(self) -> None:
        for symbol in list(self.open_quotes):
            book = self.books.get(symbol)
            if book:
                await self._cancel_quotes(symbol, book)

    async def resume(self) -> None:
        """Lève l'arrêt d'urgence + la pause (commande /resume, dashboard)."""
        self.halt_reason = None
        self.paused = False
        # repart sur une nouvelle référence de perte pour ne pas re-halter aussitôt
        for symbol, book in self.books.items():
            mid = self.mids.get(symbol)
            if mid:
                book.day_start_equity = book.equity(mid)
        self._save_state()

    async def pause(self) -> None:
        self.paused = True
        await self._cancel_all_quotes()
        self._save_state()

    # ------------------------------------------------------------------
    # État / statut
    # ------------------------------------------------------------------
    def _book(self, symbol: str, raw: dict, mid: float) -> MMBook:
        book = self.books.get(symbol)
        if book is None:
            capital = float(raw.get("capital_usdt", 20.0))
            target = float(raw.get("target_base_pct", 0.5))
            book = MMBook(symbol, {
                "usdt": capital * (1 - target),
                "base_qty": (capital * target) / mid if mid > 0 else 0.0,
                "avg_cost": mid,   # le stock initial est valorisé au mid du démarrage
                "initial_capital": capital,
            })
            self.books[symbol] = book
            log.info("%s — capital MM initialisé : %.2f USDT + %.6g base",
                     symbol, book.usdt, book.base_qty)
        return book

    @staticmethod
    def _mid(depth: dict, own: list | None = None) -> float | None:
        """Mid price du carnet, en ignorant les niveaux où seuls nos ordres sont posés
        (sinon en live le bot calculerait son mid... sur ses propres quotes)."""
        own_prices = {o["price"] for o in own or []}
        bids = [(p, q) for p, q in depth["bids"] if p not in own_prices]
        asks = [(p, q) for p, q in depth["asks"] if p not in own_prices]
        bid = bids[0][0] if bids else None
        ask = asks[0][0] if asks else None
        if bid and ask:
            return (bid + ask) / 2
        return bid or ask

    def status(self) -> dict:
        pairs = {}
        for symbol, book in self.books.items():
            mid = self.mids.get(symbol, 0.0)
            equity = book.equity(mid)
            pairs[symbol] = {
                "mid": mid,
                "usdt": book.usdt,
                "base_qty": book.base_qty,
                "base_value": book.base_qty * mid,
                "avg_cost": book.avg_cost,
                "equity": equity,
                "initial_capital": book.initial_capital,
                "inventory_pct": inventory_ratio(book.base_qty, book.usdt, mid) * 100,
                "day_pnl": equity - book.day_start_equity,
                "total_pnl": equity - book.initial_capital,
                "fills_today": book.fills_today,
                "vol_paused": self.vol_paused.get(symbol, False),
                "quotes": sorted(
                    self.open_quotes.get(symbol, []),
                    key=lambda o: -o["price"],
                ),
            }
        return {
            "enabled": self.cfg.mm_enabled,
            "paused": self.paused,
            "halted": self.halt_reason,
            "last_error": self.last_error,
            "refresh_seconds": self.cfg.mm_refresh_seconds,
            "pairs": pairs,
        }

    async def notify(self, msg: str) -> None:
        for fn in self.notifiers:
            try:
                await fn(msg)
            except Exception:
                log.warning("Échec d'une notification", exc_info=True)

    # ------------------------------------------------------------------
    def _save_state(self) -> None:
        self.state_path.write_text(json.dumps(
            {sym: b.to_dict() for sym, b in self.books.items()}, indent=2,
        ))

    def _load_state(self) -> None:
        if self.state_path.exists():
            data = json.loads(self.state_path.read_text())
            self.books = {sym: MMBook(sym, st) for sym, st in data.items()}

"""Broker simulé (paper trading) — exécute les ordres virtuellement aux prix réels.

État persisté dans data/paper_state.json pour survivre aux redémarrages.
"""
import json
from pathlib import Path


class PaperBroker:
    def __init__(self, state_path: Path, initial_usdt: float, fee_pct: float):
        self.state_path = state_path
        self.fee_pct = fee_pct
        self.usdt = initial_usdt
        self.positions: dict = {}  # {symbol: {"qty": float, "entry_price": float}}
        self._load()

    # ------------------------------------------------------------------
    def buy(self, symbol: str, amount_usdt: float, price: float) -> dict:
        if amount_usdt > self.usdt + 1e-9:
            raise ValueError(f"Solde USDT insuffisant ({self.usdt:.2f} < {amount_usdt:.2f})")
        fee = amount_usdt * self.fee_pct
        qty = (amount_usdt - fee) / price
        self.usdt -= amount_usdt
        pos = self.positions.get(symbol)
        if pos:  # moyenne pondérée si on renforce
            total_qty = pos["qty"] + qty
            pos["entry_price"] = (pos["qty"] * pos["entry_price"] + qty * price) / total_qty
            pos["qty"] = total_qty
        else:
            self.positions[symbol] = {"qty": qty, "entry_price": price}
        self._save()
        return {"qty": qty, "price": price, "fee": fee, "amount_usdt": amount_usdt}

    def sell(self, symbol: str, price: float) -> dict:
        pos = self.positions.pop(symbol, None)
        if not pos:
            raise ValueError(f"Aucune position ouverte sur {symbol}")
        gross = pos["qty"] * price
        fee = gross * self.fee_pct
        proceeds = gross - fee
        self.usdt += proceeds
        cost = pos["qty"] * pos["entry_price"]
        pnl = proceeds - cost
        self._save()
        return {
            "qty": pos["qty"], "price": price, "fee": fee,
            "amount_usdt": proceeds, "pnl": pnl, "entry_price": pos["entry_price"],
        }

    def equity(self, prices: dict) -> float:
        """Valeur totale du portefeuille (USDT + positions au prix du marché)."""
        total = self.usdt
        for sym, pos in self.positions.items():
            px = prices.get(sym)
            if px:
                total += pos["qty"] * px
        return total

    # ------------------------------------------------------------------
    def _save(self) -> None:
        self.state_path.write_text(
            json.dumps({"usdt": self.usdt, "positions": self.positions}, indent=2)
        )

    def _load(self) -> None:
        if self.state_path.exists():
            state = json.loads(self.state_path.read_text())
            self.usdt = state.get("usdt", self.usdt)
            self.positions = state.get("positions", {})

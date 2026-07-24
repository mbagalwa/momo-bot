"""Gestion du risque : taille des positions, stop-loss, take-profit.

Sorties dynamiques (si use_atr) :
  - stop-loss initial   : entrée − ATR × atr_sl_mult
  - take-profit         : entrée + ATR × atr_tp_mult
  - break-even          : dès +breakeven_after_pct, le stop remonte à l'entrée
  - trailing stop       : le stop suit le plus haut atteint − ATR × trail_atr_mult
Sans ATR (use_atr: false ou ATR indisponible), retombe sur les pourcentages
fixes stop_loss_pct / take_profit_pct historiques.
"""


class RiskManager:
    def __init__(self, risk_cfg: dict):
        self.cfg = risk_cfg

    @property
    def max_position_pct(self) -> float:
        return float(self.cfg.get("max_position_pct", 0.30))

    @property
    def stop_loss_pct(self) -> float:
        return float(self.cfg.get("stop_loss_pct", 0.03))

    @property
    def take_profit_pct(self) -> float:
        return float(self.cfg.get("take_profit_pct", 0.05))

    @property
    def min_order_usdt(self) -> float:
        return float(self.cfg.get("min_order_usdt", 5.0))

    @property
    def max_open_positions(self) -> int:
        return int(self.cfg.get("max_open_positions", 3))

    @property
    def use_atr(self) -> bool:
        return bool(self.cfg.get("use_atr", True))

    @property
    def atr_sl_mult(self) -> float:
        return float(self.cfg.get("atr_sl_mult", 2.0))

    @property
    def atr_tp_mult(self) -> float:
        return float(self.cfg.get("atr_tp_mult", 3.5))

    @property
    def trailing(self) -> bool:
        return bool(self.cfg.get("trailing", True))

    @property
    def trail_atr_mult(self) -> float:
        return float(self.cfg.get("trail_atr_mult", 2.5))

    @property
    def breakeven_after_pct(self) -> float:
        return float(self.cfg.get("breakeven_after_pct", 0.02))

    def position_size(self, equity: float, available_usdt: float) -> float:
        """Montant USDT à engager sur un nouveau trade. 0 si trop petit."""
        size = min(equity * self.max_position_pct, available_usdt)
        return size if size >= self.min_order_usdt else 0.0

    def check_exit(self, pos: dict, price: float) -> str | None:
        """Vérifie les seuils de sortie d'une position.

        `pos` : {entry_price, qty, atr?, high?} — le plus haut atteint (high)
        est mis à jour ici (repart du prix courant après un redémarrage).
        Retourne 'STOP_LOSS' / 'TRAILING_STOP' / 'TAKE_PROFIT' ou None.
        """
        entry = float(pos["entry_price"])
        high = max(float(pos.get("high", entry)), price)
        pos["high"] = high
        atr = float(pos.get("atr", 0.0))
        dynamic = self.use_atr and atr > 0

        initial_sl = entry - atr * self.atr_sl_mult if dynamic \
            else entry * (1 - self.stop_loss_pct)
        tp = entry + atr * self.atr_tp_mult if dynamic \
            else entry * (1 + self.take_profit_pct)

        stop = initial_sl
        # break-even : le stop ne peut plus repasser sous l'entrée
        if self.breakeven_after_pct > 0 and high >= entry * (1 + self.breakeven_after_pct):
            stop = max(stop, entry)
        # trailing : le stop suit le plus haut
        if self.trailing:
            trail = high - atr * self.trail_atr_mult if dynamic \
                else high * (1 - self.stop_loss_pct)
            stop = max(stop, trail)

        if price >= tp:
            return "TAKE_PROFIT"
        if price <= stop:
            return "STOP_LOSS" if stop <= initial_sl else "TRAILING_STOP"
        return None

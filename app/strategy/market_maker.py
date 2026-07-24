"""Market making — calcul des quotes bid/ask autour du mid price.

Principe :
  - on quote des deux côtés du carnet à mid ± spread/2 (sur N niveaux)
  - le *skew d'inventaire* décale les quotes pour ramener l'inventaire vers
    sa cible : trop de SAF → quotes décalées vers le bas (la vente devient
    plus attractive, l'achat moins), et inversement
  - au-delà de l'inventaire max on coupe carrément le côté acheteur (ou
    vendeur), pour ne jamais accumuler sans limite pendant une tendance

Ce module est pur (aucun appel réseau) : il prend un état et rend des quotes.
L'exécution (placement, annulation, fills) est gérée par core/mm_engine.py.
"""
import math
from dataclasses import dataclass


@dataclass
class Quote:
    side: str      # "BUY" | "SELL"
    price: float
    qty: float     # en base currency (SAF)
    level: int     # 1 = le plus proche du mid


@dataclass
class MMParams:
    """Paramètres de quoting d'une paire (section market_making du config.yaml)."""
    spread_pct: float = 0.008          # spread total niveau 1 (0,8 %)
    levels: int = 2                    # niveaux de quotes de chaque côté
    level_step_pct: float = 0.004      # écart additionnel entre niveaux
    order_size_usdt: float = 5.0       # taille de chaque ordre, en USDT
    target_base_pct: float = 0.5       # part idéale du capital en base (50/50)
    max_inventory_pct: float = 0.75    # au-delà : plus d'achats (resp. ventes)
    inventory_skew: float = 1.0        # intensité du skew (0 = désactivé)
    min_spread_pct: float = 0.002      # spread minimal après skew
    price_decimals: int = 6
    qty_decimals: int = 2

    @classmethod
    def from_cfg(cls, cfg: dict) -> "MMParams":
        fields = cls.__dataclass_fields__
        return cls(**{k: type(fields[k].default)(v)
                      for k, v in cfg.items() if k in fields})


def _floor(x: float, decimals: int) -> float:
    """Arrondi vers le bas — la quantité ne doit jamais dépasser le budget."""
    m = 10 ** decimals
    return math.floor(x * m) / m


def inventory_ratio(base_qty: float, usdt: float, mid: float) -> float:
    """Part du capital MM détenue en base currency (0.0 → tout en USDT, 1.0 → tout en SAF)."""
    base_value = base_qty * mid
    total = base_value + usdt
    return base_value / total if total > 0 else 0.0


def compute_quotes(mid: float, base_qty: float, usdt: float, p: MMParams) -> list[Quote]:
    """Grille de quotes autour du mid, décalée selon l'inventaire.

    Retourne les ordres à placer (peut ne contenir qu'un seul côté si
    l'inventaire a atteint sa limite, ou être vide si plus de capital).
    """
    if mid <= 0:
        return []

    ratio = inventory_ratio(base_qty, usdt, mid)
    # décalage du centre de quoting : ratio > cible → shift négatif (on
    # favorise la vente), borné à ±1 demi-spread pour rester raisonnable
    imbalance = ratio - p.target_base_pct                      # -0.5 .. +0.5
    shift = -imbalance * p.inventory_skew * p.spread_pct
    shift = max(-p.spread_pct / 2, min(p.spread_pct / 2, shift))
    center = mid * (1 + shift)

    # coupe un côté si l'inventaire dépasse la limite
    allow_buy = ratio < p.max_inventory_pct
    allow_sell = ratio > 1 - p.max_inventory_pct

    quotes: list[Quote] = []
    half = max(p.spread_pct, p.min_spread_pct) / 2
    avail_usdt, avail_base = usdt, base_qty
    for lvl in range(1, p.levels + 1):
        gap = half + (lvl - 1) * p.level_step_pct
        bid = round(center * (1 - gap), p.price_decimals)
        ask = round(center * (1 + gap), p.price_decimals)
        # garde-fou : le bid ne doit jamais atteindre le mid ni croiser l'ask
        bid = min(bid, round(mid * (1 - p.min_spread_pct / 2), p.price_decimals))
        ask = max(ask, round(mid * (1 + p.min_spread_pct / 2), p.price_decimals))

        if allow_buy and bid > 0:
            qty = _floor(min(p.order_size_usdt, avail_usdt) / bid, p.qty_decimals)
            cost = qty * bid
            if qty > 0 and cost >= p.order_size_usdt * 0.5:  # pas d'ordre miette
                avail_usdt -= cost
                quotes.append(Quote("BUY", bid, qty, lvl))
        if allow_sell:
            qty = _floor(min(p.order_size_usdt / ask, avail_base), p.qty_decimals)
            if qty > 0 and qty * ask >= p.order_size_usdt * 0.5:
                avail_base -= qty
                quotes.append(Quote("SELL", ask, qty, lvl))
    return quotes

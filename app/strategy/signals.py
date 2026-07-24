"""Génération des signaux BUY / SELL / HOLD à partir des indicateurs.

Logique (chaque achat doit passer 3 filtres) :
  BUY  — déclencheur : croisement haussier EMA rapide/lente (golden cross)
         hors surachat, ou RSI en survente qui remonte (rebond)
         + filtre tendance : prix au-dessus de l'EMA lente de tendance (50)
         + confirmation : histogramme MACD qui monte OU volume > moyenne
  SELL — croisement baissier EMA (death cross),
         ou RSI en surachat qui redescend,
         ou histogramme MACD qui bascule négatif après un gain
Le stop-loss / take-profit / trailing est géré par le risk manager (ATR).
"""
from dataclasses import dataclass

import pandas as pd

from .indicators import atr, ema, klines_to_df, macd, rsi, volume_sma


@dataclass
class Signal:
    action: str          # "BUY" | "SELL" | "HOLD"
    reason: str
    price: float
    rsi: float
    ema_fast: float
    ema_slow: float
    atr: float = 0.0     # volatilité au moment du signal (pour SL/TP dynamiques)


def compute_signal(klines: list, params: dict) -> Signal | None:
    df = klines_to_df(klines)
    trend_period = int(params.get("ema_trend", 50))
    min_bars = max(int(params.get("ema_slow", 21)),
                   int(params.get("rsi_period", 14)),
                   trend_period,
                   int(params.get("macd_slow", 26)) + int(params.get("macd_signal", 9))) + 5
    if len(df) < min_bars:
        return None  # pas assez d'historique

    close = df["close"]
    ema_f = ema(close, int(params.get("ema_fast", 9)))
    ema_s = ema(close, int(params.get("ema_slow", 21)))
    ema_t = ema(close, trend_period)
    r = rsi(close, int(params.get("rsi_period", 14)))
    _, _, hist = macd(close,
                      int(params.get("macd_fast", 12)),
                      int(params.get("macd_slow", 26)),
                      int(params.get("macd_signal", 9)))
    a = atr(df, int(params.get("atr_period", 14)))

    oversold = float(params.get("rsi_oversold", 30))
    overbought = float(params.get("rsi_overbought", 70))
    vol_factor = float(params.get("volume_factor", 1.2))

    price = float(close.iloc[-1])
    rsi_now, rsi_prev = float(r.iloc[-1]), float(r.iloc[-2])
    f_now, f_prev = float(ema_f.iloc[-1]), float(ema_f.iloc[-2])
    s_now, s_prev = float(ema_s.iloc[-1]), float(ema_s.iloc[-2])
    hist_now, hist_prev = float(hist.iloc[-1]), float(hist.iloc[-2])
    atr_now = float(a.iloc[-1])

    cross_up = f_prev <= s_prev and f_now > s_now
    cross_down = f_prev >= s_prev and f_now < s_now

    # filtres de qualité pour les achats
    uptrend = price > float(ema_t.iloc[-1])
    # pente de l'EMA de tendance : un rebond ne s'achète que si le fond de
    # tendance monte encore (sinon c'est un couteau qui tombe)
    slope_bars = int(params.get("trend_slope_bars", 10))
    trend_rising = float(ema_t.iloc[-1]) > float(ema_t.iloc[-1 - slope_bars])
    macd_rising = hist_now > hist_prev
    vol_ok = True
    if "volume" in df.columns and df["volume"].notna().any():
        v_avg = float(volume_sma(df["volume"], int(params.get("volume_period", 20))).iloc[-1])
        vol_ok = v_avg <= 0 or float(df["volume"].iloc[-1]) >= v_avg * vol_factor
    confirmed = macd_rising or vol_ok

    action, reason = "HOLD", "aucun signal"
    if cross_up and rsi_now < overbought:
        if not uptrend:
            reason = f"golden cross ignoré : sous l'EMA {trend_period} (contre-tendance)"
        elif not confirmed:
            reason = "golden cross ignoré : ni MACD ni volume ne confirment"
        else:
            action, reason = "BUY", f"golden cross EMA confirmé (RSI {rsi_now:.1f}, MACD↑)"
    elif rsi_now < oversold and rsi_now > rsi_prev:
        if not trend_rising:
            reason = f"rebond RSI ({rsi_now:.1f}) ignoré : tendance de fond baissière"
        elif not macd_rising:
            reason = f"rebond RSI ({rsi_now:.1f}) ignoré : MACD encore baissier"
        else:
            action, reason = "BUY", f"rebond RSI en survente ({rsi_now:.1f}) + MACD↑"
    elif cross_down:
        action, reason = "SELL", f"death cross EMA (RSI {rsi_now:.1f})"
    elif rsi_now > overbought and rsi_now < rsi_prev:
        action, reason = "SELL", f"repli RSI en surachat ({rsi_now:.1f})"
    elif hist_prev > 0 and hist_now < 0:
        action, reason = "SELL", "histogramme MACD passé négatif"

    return Signal(action, reason, price, round(rsi_now, 2), f_now, s_now, atr_now)

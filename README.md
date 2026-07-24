# 🤖 Coinstore Trading Bot

Bot de trading spot automatisé pour [Coinstore](https://www.coinstore.com), avec
deux stratégies indépendantes :

1. **Trend-following** — étudie le marché (RSI, croisements EMA), achète et vend
   selon les signaux, avec stop-loss / take-profit.
2. **Market making** — place en continu des ordres limit d'achat et de vente
   autour du prix (spread), pour fournir de la liquidité, resserrer le carnet
   et générer du volume *organique*. Gestion d'inventaire avec skew, plafond de
   perte journalière, pause volatilité.

- **Mode paper** (par défaut) : simulation sur les **vrais prix** du marché
- **Mode live** : ordres réels via l'API Coinstore (clés API requises)
- **Dashboard web** : équité / positions / signaux / trades + quotes MM + inventaire
- **Bot Telegram** (optionnel) : contrôle mobile + notifications de chaque trade

## Installation

```bash
cd coinstore-bot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

## Lancement

```bash
.venv/bin/python run.py
```

Puis ouvre le dashboard : **http://127.0.0.1:8000**

## Configuration (`config.yaml`)

| Clé | Description |
|---|---|
| `mode` | `paper` (simulation) ou `live` (argent réel) |
| `initial_balance_usdt` | capital de départ en simulation (50 par défaut) |
| `pairs` | paires tradées — `true` = active, `false` = inactive |
| `strategy.timeframe` | bougies analysées : `1min`, `5min`, `15min`, `60min`… |
| `strategy.ema_fast/slow` | périodes des EMA (croisement = signal) |
| `strategy.rsi_*` | période et seuils RSI (survente / surachat) |
| `risk.max_position_pct` | % max du capital par position |
| `risk.stop_loss_pct` / `take_profit_pct` | sortie automatique à -3% / +5% |
| `risk.max_open_positions` | positions simultanées max |
| `engine.poll_seconds` | fréquence d'analyse du marché |

Les paires peuvent aussi être activées/désactivées **sans redémarrer** via le
dashboard web ou Telegram (`/on BTCUSDT`, `/off BTCUSDT`).

## Market making (`market_making` dans config.yaml)

| Clé | Description |
|---|---|
| `enabled` | active le market maker |
| `refresh_seconds` | fréquence du cycle de quoting (~15 s) |
| `pairs.<SYMBOL>.capital_usdt` | budget dédié au MM (réparti ~50/50 USDT/base au 1er démarrage) |
| `spread_pct` | spread total du niveau 1 (0.008 = ±0,4 % autour du mid) |
| `levels` / `level_step_pct` | nombre de niveaux de quotes et écart entre eux |
| `order_size_usdt` | taille de chaque ordre (≥ minimum de la paire, souvent 5 USDT) |
| `requote_threshold_pct` | requote si le mid a bougé de plus de ce seuil |
| `target_base_pct` / `max_inventory_pct` | inventaire cible et limite (au-delà : un seul côté quoté) |
| `inventory_skew` | intensité du recentrage (les quotes se décalent pour rééquilibrer) |
| `maker_fee_pct` | frais maker Coinstore de la paire (à vérifier !) |
| `max_daily_loss_usdt` | perte jour max → **arrêt automatique** jusqu'à minuit UTC (ou `/resume`) |
| `volatility_pause_pct` / `volatility_window_s` | quotes retirées si le prix bouge trop vite, reprise auto |
| `price_decimals` / `qty_decimals` | précision prix/quantité de la paire |

Fonctionnement : à chaque cycle le bot lit le carnet, calcule le mid (en
ignorant ses propres ordres), vérifie les garde-fous, détecte les fills
(journalisés + notifiés Telegram), puis annule/replace ses quotes si le prix
a dérivé. Le P&L vient du spread capturé sur les allers-retours.

**En live** : le compte doit réellement détenir l'USDT **et** la base currency
(ex. SAF) correspondant à `capital_usdt` — le bot ne fait pas d'achat initial.
Au démarrage il annule tous les ordres ouverts de la paire (`cancelAll`) pour
repartir d'un carnet propre.

> ⚖️ **Éthique & conformité** : ce module place de vrais ordres exécutables par
> n'importe qui — c'est du market making légitime. Ne le configurez jamais pour
> trader contre vos propres comptes (wash trading) : c'est interdit par
> Coinstore et par la plupart des juridictions.

## Stratégie directionnelle

Chaque achat doit passer **trois filtres** :

- **Déclencheur** : croisement haussier EMA 9/21 (golden cross) hors surachat,
  ou rebond du RSI depuis la zone de survente (< 30)
- **Filtre tendance** : prix au-dessus de l'EMA 50 — pas d'achat à contre-tendance
- **Confirmation** : histogramme MACD en hausse, ou volume > 1,2× la moyenne

**Ventes** : death cross EMA, repli du RSI depuis le surachat (> 70), ou
bascule négative de l'histogramme MACD.

**Sorties dynamiques** (vérifiées à chaque tick, adaptées à la volatilité ATR) :

- stop-loss initial à −2×ATR, take-profit à +3,5×ATR
- **break-even** : dès +2 %, le stop ne peut plus repasser sous le prix d'entrée
- **trailing stop** : le stop suit le plus haut atteint (−2,5×ATR) — on laisse
  courir les tendances au lieu de vendre à +5 % fixe

`use_atr: false` dans `config.yaml` restaure les anciens seuils fixes (−3 %/+5 %).

## Telegram (optionnel)

1. Crée un bot via [@BotFather](https://t.me/BotFather) → copie le token dans `.env` (`TELEGRAM_BOT_TOKEN`)
2. Lance le bot, envoie `/id` à ton bot Telegram → copie le chat id dans `.env` (`TELEGRAM_CHAT_ID`)
3. Redémarre. Commandes : `/status`, `/pairs`, `/on`, `/off`, `/pnl`, `/trades`, `/pause`, `/resume`

Si `TELEGRAM_CHAT_ID` est défini, **seul ce chat** peut contrôler le bot.

## Passer en mode live (argent réel)

> ⚠️ **À ne faire qu'après avoir validé la stratégie en paper trading sur
> plusieurs semaines.** Le trading comporte un risque réel de perte.

1. Sur Coinstore : compte → API Management → crée une clé avec permission *trade*
   (jamais *withdraw*), copie clé + secret dans `.env`
2. Dans `config.yaml` : `mode: live`
3. Redémarre — la stratégie trend utilisera ton solde USDT réel **moins la
   part USDT réservée au market making** (les deux stratégies partagent le
   compte mais jamais le même budget). Le compte doit aussi détenir la base
   currency (ex. SAF) du capital MM.

Notes en live :
- Le bot envoie des ordres **MARKET** (achat en montant USDT, vente en quantité)
- Vérifie le montant minimum d'ordre de chaque paire sur Coinstore (souvent ~5 USDT)
- Les frais spot Coinstore (~0,2%) sont estimés via `risk.trade_fee_pct`

## Structure

```
coinstore-bot/
├── run.py                     # point d'entrée (moteur + web + telegram)
├── config.yaml                # configuration éditable
├── app/
│   ├── config.py              # chargement config + secrets .env
│   ├── exchange/
│   │   ├── coinstore.py       # client API (marché + ordres signés HMAC)
│   │   └── paper.py           # broker simulé
│   ├── strategy/
│   │   ├── indicators.py      # EMA, RSI
│   │   ├── signals.py         # logique BUY/SELL/HOLD
│   │   └── market_maker.py    # calcul des quotes (spread, skew d'inventaire)
│   ├── core/
│   │   ├── engine.py          # boucle principale de trading
│   │   ├── mm_engine.py       # boucle de market making (quotes, fills, garde-fous)
│   │   ├── risk.py            # position sizing, SL/TP
│   │   └── journal.py         # historique SQLite
│   ├── web/                   # dashboard FastAPI
│   └── telegram/              # bot Telegram
└── data/                      # état du broker + journal (créé au 1er run)
```

## Avertissement

Ce logiciel est fourni à titre éducatif. Le trading de cryptomonnaies est
hautement risqué : n'investis que ce que tu peux te permettre de perdre.
Aucune stratégie ne garantit des profits.

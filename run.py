"""Point d'entrée — lance le moteur de trading, le dashboard web et le bot Telegram.

    python run.py
"""
import asyncio
import logging

import uvicorn

from app.config import Config, DATA_DIR
from app.core.engine import TradingEngine
from app.core.journal import Journal
from app.core.mm_engine import MMEngine
from app.exchange.coinstore import CoinstoreClient
from app.exchange.paper import PaperBroker
from app.web.server import create_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s — %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("main")


async def main() -> None:
    cfg = Config()
    client = CoinstoreClient(cfg.api_key, cfg.api_secret)
    journal = Journal(DATA_DIR / "journal.db")
    broker = PaperBroker(
        DATA_DIR / "paper_state.json",
        initial_usdt=cfg.initial_balance,
        fee_pct=float(cfg.risk.get("trade_fee_pct", 0.002)),
    )

    if cfg.mode == "live":
        if not cfg.api_key or not cfg.api_secret:
            raise SystemExit(
                "Mode live activé mais clés API manquantes dans .env "
                "(COINSTORE_API_KEY / COINSTORE_API_SECRET)"
            )
        # En live, on synchronise le solde USDT réel comme point de départ,
        # en réservant la part USDT du capital market making (les deux
        # stratégies partagent le même compte — jamais le même budget).
        balances = await client.balances()
        usdt_real = balances.get("USDT", 0.0)
        mm_reserved = 0.0
        if cfg.mm_enabled:
            for p in cfg.mm_pairs.values():
                p = p or {}
                capital = float(p.get("capital_usdt", 20.0))
                target = float(p.get("target_base_pct", 0.5))
                mm_reserved += capital * (1 - target)
        broker.usdt = max(0.0, usdt_real - mm_reserved)
        log.warning("⚠️  MODE LIVE — USDT réel: %.2f | réservé MM: %.2f | dispo trend: %.2f",
                    usdt_real, mm_reserved, broker.usdt)
        if usdt_real < mm_reserved:
            log.warning("⚠️  Solde USDT insuffisant pour couvrir le capital MM configuré !")

    engine = TradingEngine(cfg, client, broker, journal)

    tasks = [asyncio.create_task(engine.run(), name="engine")]

    # Market maker (optionnel — section market_making du config.yaml)
    mm = None
    if cfg.mm_enabled and cfg.mm_pairs:
        mm = MMEngine(cfg, client, journal, DATA_DIR / "mm_state.json")
        mm.notifiers = engine.notifiers  # mêmes canaux de notification
        tasks.append(asyncio.create_task(mm.run(), name="mm"))
        log.info("Market making actif sur : %s", ", ".join(cfg.mm_pairs))

    # Dashboard web
    web_app = create_app(engine, mm)
    server = uvicorn.Server(uvicorn.Config(
        web_app, host=cfg.web_host, port=cfg.web_port, log_level="warning",
    ))
    tasks.append(asyncio.create_task(server.serve(), name="web"))
    log.info("Dashboard web : http://%s:%s", cfg.web_host, cfg.web_port)

    # Bot Telegram (optionnel)
    if cfg.telegram_token:
        from app.telegram.bot import TelegramBot
        tg = TelegramBot(engine, cfg.telegram_token, cfg.telegram_chat_id, mm=mm)
        tasks.append(asyncio.create_task(tg.run(), name="telegram"))
    else:
        log.info("Telegram désactivé (pas de TELEGRAM_BOT_TOKEN dans .env)")

    try:
        await asyncio.gather(*tasks)
    finally:
        await client.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nArrêt du bot. À bientôt 👋")

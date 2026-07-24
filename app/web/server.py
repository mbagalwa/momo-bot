"""Dashboard web — FastAPI. Vue + contrôle du bot (toggle paires, pause)."""
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from ..core.engine import TradingEngine

STATIC = Path(__file__).parent / "static"


class PairToggle(BaseModel):
    symbol: str
    active: bool


class PairAdd(BaseModel):
    symbol: str


class OrderCancel(BaseModel):
    symbol: str
    ordId: int


def create_app(engine: TradingEngine, mm=None) -> FastAPI:
    app = FastAPI(title="Coinstore Trading Bot")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return (STATIC / "index.html").read_text(encoding="utf-8")

    @app.get("/api/status")
    async def status():
        return engine.status()

    @app.get("/api/mm")
    async def mm_status():
        """État du market maker : quotes actives, inventaire, P&L."""
        if mm is None:
            return {"enabled": False}
        return mm.status()

    @app.get("/api/trades")
    async def trades(limit: int = 50):
        return engine.journal.recent(limit)

    @app.get("/api/account")
    async def account():
        """Compte Coinstore réel : soldes + ordres en attente (nécessite les clés API)."""
        if not engine.cfg.api_key or not engine.cfg.api_secret:
            return {"connected": False, "error": "Clés API non configurées dans .env"}
        try:
            overview = await engine.client.account_overview(engine.prices)
            return {"connected": True, **overview}
        except Exception as e:
            return {"connected": False, "error": str(e)}

    @app.post("/api/orders/cancel")
    async def cancel_order(body: OrderCancel):
        """Annule un ordre en attente sur le compte réel."""
        try:
            result = await engine.client.cancel_order(body.symbol.upper(), body.ordId)
            await engine.notify(f"🗑 Ordre {body.ordId} sur {body.symbol.upper()} annulé (via dashboard)")
            return {"ok": True, "result": result}
        except Exception as e:
            raise HTTPException(400, str(e))

    @app.post("/api/pairs")
    async def toggle_pair(body: PairToggle):
        symbol = body.symbol.upper()
        if symbol not in engine.cfg.pairs:
            raise HTTPException(404, f"Paire inconnue: {symbol}")
        engine.cfg.set_pair(symbol, body.active)
        return {"ok": True, "pairs": engine.cfg.pairs}

    @app.post("/api/pairs/add")
    async def add_pair(body: PairAdd):
        symbol = body.symbol.upper().strip()
        if not symbol.endswith("USDT"):
            raise HTTPException(400, "Seules les paires en USDT sont supportées (ex: BTCUSDT)")
        # vérifie que la paire existe sur Coinstore
        tickers = await engine.client.tickers()
        if symbol not in tickers:
            raise HTTPException(404, f"{symbol} n'existe pas sur Coinstore")
        engine.cfg.set_pair(symbol, False)
        return {"ok": True, "pairs": engine.cfg.pairs}

    @app.post("/api/pause")
    async def pause():
        engine.paused = True
        if mm is not None:
            await mm.pause()  # retire aussi les quotes du carnet
        await engine.notify("⏸ Bot mis en pause (via dashboard)")
        return {"ok": True, "paused": True}

    @app.post("/api/resume")
    async def resume():
        engine.paused = False
        if mm is not None:
            await mm.resume()
        await engine.notify("▶️ Bot relancé (via dashboard)")
        return {"ok": True, "paused": False}

    return app

"""Client API Coinstore — données de marché publiques + endpoints privés signés.

Doc officielle : https://coinstore-openapi.github.io/en/
Signature : double HMAC-SHA256
  1. clé intermédiaire = HMAC(secret, str(expires_ms // 30000))
  2. signature        = HMAC(clé intermédiaire, payload)
Headers : X-CS-APIKEY, X-CS-EXPIRES (ms), X-CS-SIGN
"""
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import httpx

BASE_URL = "https://api.coinstore.com/api"


class CoinstoreError(Exception):
    pass


class CoinstoreClient:
    def __init__(self, api_key: str = "", api_secret: str = ""):
        self.api_key = api_key
        self.api_secret = api_secret
        self._http = httpx.AsyncClient(base_url=BASE_URL, timeout=15)

    async def close(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------
    # Marché (public)
    # ------------------------------------------------------------------
    async def tickers(self) -> dict:
        """Tous les tickers 24h. Retourne {symbol: {close, open, high, low, ...}}."""
        r = await self._http.get("/v1/market/tickers")
        data = self._unwrap(r)
        return {t["symbol"].upper(): t for t in data}

    async def klines(self, symbol: str, period: str = "5min", size: int = 150) -> list:
        """Bougies OHLCV. Retourne une liste de dicts {open, high, low, close, volume, startTime}."""
        r = await self._http.get(
            f"/v1/market/kline/{symbol}", params={"period": period, "size": size}
        )
        data = self._unwrap(r)
        items = data.get("item", data) if isinstance(data, dict) else data
        return items or []

    async def latest_price(self, symbol: str) -> float:
        ticks = await self.tickers()
        t = ticks.get(symbol.upper())
        if not t:
            raise CoinstoreError(f"Symbole introuvable: {symbol}")
        return float(t["close"])

    async def depth(self, symbol: str, size: int = 20) -> dict:
        """Carnet d'ordres. Retourne {"bids": [(prix, qté)...], "asks": [(prix, qté)...]}
        triés du meilleur au moins bon prix."""
        r = await self._http.get(
            f"/v1/market/depth/{symbol}", params={"depth": size}
        )
        data = self._unwrap(r)
        raw_bids = data.get("b") or data.get("bids") or []
        raw_asks = data.get("a") or data.get("asks") or []
        bids = sorted(
            [(float(p), float(q)) for p, q, *_ in raw_bids], key=lambda x: -x[0]
        )
        asks = sorted(
            [(float(p), float(q)) for p, q, *_ in raw_asks], key=lambda x: x[0]
        )
        return {"bids": bids, "asks": asks}

    # ------------------------------------------------------------------
    # Privé (signé)
    # ------------------------------------------------------------------
    async def balances(self) -> dict:
        """Soldes spot disponibles. Retourne {currency: available}."""
        full = await self.balances_full()
        return {cur: b["available"] for cur, b in full.items()}

    async def balances_full(self) -> dict:
        """Soldes complets. Retourne {currency: {available, frozen}}."""
        data = await self._private("POST", "/spot/accountList", body={})
        out: dict = {}
        for row in data or []:
            cur = row["currency"].upper()
            entry = out.setdefault(cur, {"available": 0.0, "frozen": 0.0})
            kind = "available" if int(row.get("type", 1)) == 1 else "frozen"
            entry[kind] += float(row["balance"])
        return out

    async def place_market_buy(self, symbol: str, amount_usdt: float) -> dict:
        """Achat au marché : on précise le montant en USDT (ordAmt)."""
        body = {
            "symbol": symbol,
            "side": "BUY",
            "ordType": "MARKET",
            "ordAmt": str(round(amount_usdt, 4)),
            "timestamp": int(time.time() * 1000),
        }
        return await self._private("POST", "/trade/order/place", body=body)

    async def place_market_sell(self, symbol: str, qty: float) -> dict:
        """Vente au marché : on précise la quantité en base currency (ordQty)."""
        body = {
            "symbol": symbol,
            "side": "SELL",
            "ordType": "MARKET",
            "ordQty": str(round(qty, 6)),
            "timestamp": int(time.time() * 1000),
        }
        return await self._private("POST", "/trade/order/place", body=body)

    async def place_limit_order(self, symbol: str, side: str, price: float, qty: float) -> int:
        """Ordre limit (maker). Retourne l'ordId Coinstore."""
        body = {
            "symbol": symbol,
            "side": side.upper(),           # BUY | SELL
            "ordType": "LIMIT",
            "ordPrice": f"{price:f}".rstrip("0").rstrip("."),
            "ordQty": f"{qty:f}".rstrip("0").rstrip("."),
            "timestamp": int(time.time() * 1000),
        }
        data = await self._private("POST", "/trade/order/place", body=body)
        ord_id = (data or {}).get("ordId") if isinstance(data, dict) else data
        if not ord_id:
            raise CoinstoreError(f"Pas d'ordId dans la réponse: {data}")
        return int(ord_id)

    async def order_info(self, ord_id: int) -> dict:
        """Détail d'un ordre (état, quantité exécutée, prix moyen)."""
        data = await self._private(
            "GET", "/v2/trade/order/orderInfo", params={"ordId": ord_id}
        )
        if isinstance(data, list):  # certaines versions renvoient une liste
            data = data[0] if data else {}
        return {
            "ordId": ord_id,
            "state": (data.get("ordStatus") or data.get("ordState") or "").upper(),
            "filled_qty": float(data.get("cumQty") or 0),
            "avg_price": float(data.get("avgPrice") or data.get("ordPrice") or 0),
            "price": float(data.get("ordPrice") or 0),
            "qty": float(data.get("ordQty") or 0),
            "side": (data.get("side") or "").upper(),
        }

    async def cancel_order(self, symbol: str, order_id: int) -> dict:
        body = {"symbol": symbol, "ordId": order_id}
        return await self._private("POST", "/trade/order/cancel", body=body)

    async def cancel_all(self, symbol: str) -> dict:
        """Annule tous les ordres ouverts sur une paire."""
        body = {"symbol": symbol}
        return await self._private("POST", "/trade/order/cancelAll", body=body)

    async def active_orders(self, symbol: str | None = None) -> list:
        """Ordres ouverts (en attente) sur le compte."""
        params = {"symbol": symbol} if symbol else {}
        data = await self._private("GET", "/v2/trade/order/active", params=params)
        if isinstance(data, dict):  # certaines versions renvoient {list: [...]}
            data = data.get("list", data.get("data", []))
        return data or []

    async def account_overview(self, prices: dict | None = None) -> dict:
        """Vue d'ensemble du compte réel : soldes (dispo + gelés) + ordres en attente."""
        balances = await self.balances_full()
        orders = await self.active_orders()
        open_orders = []
        for o in orders:
            open_orders.append({
                "ordId": o.get("ordId") or o.get("orderId"),
                "symbol": (o.get("symbol") or "").upper(),
                "side": o.get("side"),
                "ordType": o.get("ordType"),
                "price": float(o.get("ordPrice") or 0),
                "qty": float(o.get("ordQty") or 0),
                "filled": float(o.get("cumQty") or 0),
                "state": o.get("ordStatus") or o.get("ordState"),
                "timestamp": o.get("timestamp"),
            })
        # valorisation du compte en USDT si on a les prix
        total_usdt = 0.0
        holdings = []
        for cur, b in sorted(balances.items()):
            total = b["available"] + b["frozen"]
            if total <= 0:
                continue
            value = None
            if cur == "USDT":
                value = total
            elif prices and f"{cur}USDT" in prices:
                value = total * prices[f"{cur}USDT"]
            if value:
                total_usdt += value
            holdings.append({
                "currency": cur, "available": b["available"],
                "frozen": b["frozen"], "value_usdt": value,
            })
        return {"holdings": holdings, "open_orders": open_orders, "total_value_usdt": total_usdt}

    # ------------------------------------------------------------------
    # Interne
    # ------------------------------------------------------------------
    def _sign(self, payload: str, expires: int) -> str:
        expires_key = str(expires // 30000).encode()
        derived = hmac.new(
            self.api_secret.encode(), expires_key, hashlib.sha256
        ).hexdigest().encode()
        return hmac.new(derived, payload.encode(), hashlib.sha256).hexdigest()

    async def _private(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        if not self.api_key or not self.api_secret:
            raise CoinstoreError(
                "Clés API manquantes — renseigne COINSTORE_API_KEY / COINSTORE_API_SECRET dans .env"
            )
        expires = int(time.time() * 1000)
        query = urlencode(params) if params else ""
        raw_body = json.dumps(body, separators=(",", ":")) if body is not None else ""
        payload = query + raw_body
        headers = {
            "X-CS-APIKEY": self.api_key,
            "X-CS-EXPIRES": str(expires),
            "X-CS-SIGN": self._sign(payload, expires),
            "Content-Type": "application/json",
            "exch-language": "en_US",
        }
        r = await self._http.request(
            method,
            path,
            params=params or None,
            content=raw_body or None,
            headers=headers,
        )
        return self._unwrap(r)

    @staticmethod
    def _unwrap(r: httpx.Response):
        r.raise_for_status()
        payload = r.json()
        code = payload.get("code", 0)
        if code not in (0, "0", 200):
            raise CoinstoreError(f"Erreur API Coinstore code={code}: {payload}")
        return payload.get("data", payload)

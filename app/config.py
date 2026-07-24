"""Chargement et persistance de la configuration (config.yaml + .env)."""
import os
import threading
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.yaml"
DATA_DIR = ROOT / "data"

load_dotenv(ROOT / ".env")


class Config:
    """Config thread-safe, rechargeable et persistable (toggle des paires)."""

    def __init__(self, path: Path = CONFIG_PATH):
        self.path = path
        self._lock = threading.Lock()
        self.reload()
        DATA_DIR.mkdir(exist_ok=True)

    def reload(self) -> None:
        with open(self.path, "r", encoding="utf-8") as f:
            self.data = yaml.safe_load(f)

    def save(self) -> None:
        with self._lock, open(self.path, "w", encoding="utf-8") as f:
            yaml.safe_dump(self.data, f, sort_keys=False, allow_unicode=True)

    # ----- accès pratiques -----
    @property
    def mode(self) -> str:
        return self.data.get("mode", "paper")

    @property
    def pairs(self) -> dict:
        return self.data.get("pairs", {})

    @property
    def active_pairs(self) -> list:
        return [s for s, on in self.pairs.items() if on]

    def set_pair(self, symbol: str, active: bool) -> None:
        symbol = symbol.upper()
        self.data.setdefault("pairs", {})[symbol] = active
        self.save()

    @property
    def strategy(self) -> dict:
        return self.data.get("strategy", {})

    @property
    def risk(self) -> dict:
        return self.data.get("risk", {})

    @property
    def initial_balance(self) -> float:
        return float(self.data.get("initial_balance_usdt", 50.0))

    @property
    def poll_seconds(self) -> int:
        return int(self.data.get("engine", {}).get("poll_seconds", 60))

    # ----- market making -----
    @property
    def mm(self) -> dict:
        return self.data.get("market_making", {}) or {}

    @property
    def mm_enabled(self) -> bool:
        return bool(self.mm.get("enabled", False))

    @property
    def mm_refresh_seconds(self) -> int:
        return int(self.mm.get("refresh_seconds", 15))

    @property
    def mm_pairs(self) -> dict:
        return self.mm.get("pairs", {}) or {}

    @property
    def web_host(self) -> str:
        return self.data.get("web", {}).get("host", "127.0.0.1")

    @property
    def web_port(self) -> int:
        return int(self.data.get("web", {}).get("port", 8000))

    # ----- telegram -----
    @property
    def telegram_report_hours(self) -> float:
        """Intervalle du rapport d'évolution automatique (0 = désactivé)."""
        return float(self.data.get("telegram", {}).get("report_hours", 6))

    # ----- secrets (.env) -----
    @property
    def api_key(self) -> str:
        return os.getenv("COINSTORE_API_KEY", "")

    @property
    def api_secret(self) -> str:
        return os.getenv("COINSTORE_API_SECRET", "")

    @property
    def telegram_token(self) -> str:
        return os.getenv("TELEGRAM_BOT_TOKEN", "")

    @property
    def telegram_chat_id(self) -> str:
        return os.getenv("TELEGRAM_CHAT_ID", "")

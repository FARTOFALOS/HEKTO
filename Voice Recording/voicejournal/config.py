"""Где что лежит. Личные данные живут отдельно от репозитория: он публичный."""
import os
from pathlib import Path


def _data_root():
    if os.environ.get("HEKTO_DATA"):
        return Path(os.environ["HEKTO_DATA"])
    return Path("D:/HEKTO") if Path("D:/").exists() else Path.home() / "HEKTO-data"


DATA = _data_root()
DB = DATA / "journal.sqlite3"
AUDIO = DATA / "audio"
MODELS = DATA / "models"
LOGS = DATA / "logs"

HOST, PORT = "127.0.0.1", int(os.environ.get("HEKTO_PORT", "8751"))
# кому, кроме собственной страницы, можно управлять записью: экран 23.5
PAGES = {"http://127.0.0.1:8735", "http://localhost:8735"}

RATE = 16000                       # всё после захвата живёт в 16 кГц: так обучены модели речи

# источники dr-idr, только чтение
DR_IDR = Path(os.environ.get("HEKTO_DRIDR", Path.home() / "Claude" / "dr-idr"))
LIVE = DR_IDR / "lab" / ".runtime" / "live"
TRADES = DR_IDR / "lab" / ".runtime" / "trades" / "journal.sqlite3"
USAGE = DR_IDR / "lab" / ".runtime" / "usage-23-5.sqlite3"
INSTRUMENTS = ("NQ", "ES", "YM")

import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


class Config:
    DEBUG = os.getenv("DEBUG", "False") == "True"
    DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///nifty_data.db")
    REPORTS_DIR = os.getenv("REPORTS_DIR", "./reports")
    DATA_DIR = os.getenv("DATA_DIR", "./data")
    API_KEY = os.getenv("API_KEY", "")
    SECRET_KEY = os.getenv("SECRET_KEY", "your_secret_key_here")
    DB_PATH = os.getenv("DB_PATH", "./data/history/nii.duckdb")

    # --- Fyers ---
    FYERS_CLIENT_ID = os.getenv("FYERS_CLIENT_ID", "")
    FYERS_SECRET_KEY = os.getenv("FYERS_SECRET_KEY", "")
    FYERS_REDIRECT_URI = os.getenv(
        "FYERS_REDIRECT_URI",
        "https://trade.fyers.in/api-login/redirect-uri/index.html")
    FYERS_ACCESS_TOKEN = os.getenv("FYERS_ACCESS_TOKEN", "")


def ensure_dirs() -> None:
    for p in (Config.DATA_DIR, Config.REPORTS_DIR, Path(Config.DB_PATH).parent):
        Path(p).mkdir(parents=True, exist_ok=True)


settings = Config

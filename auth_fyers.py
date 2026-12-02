"""
auth_fyers.py — Fyers access token generator.

Run this once each trading day (before market open) if you want to log in
without starting the bot; `python main.py` also logs in automatically when the
token has expired. Accepts either the full redirect URL or just the auth_code.

Usage:
    python auth_fyers.py
"""
import sys

# Force UTF-8 output so special characters don't crash on cp1252 terminals
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from config import Config
from fyers_token_manager import auto_refresh_token, refresh_fyers_token_interactive

cfg = Config()
renewed, message = auto_refresh_token(cfg, force=True)
if renewed:
    print("[OK] Access token renewed from the refresh token (no browser login needed)")
    sys.exit(0)
print(f"[INFO] Automatic renewal unavailable: {message}")
ok, _ = refresh_fyers_token_interactive(cfg.FYERS_CLIENT_ID, cfg.FYERS_SECRET_KEY, cfg.FYERS_REDIRECT_URI)
sys.exit(0 if ok else 1)

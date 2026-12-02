"""FYERS token validation and interactive refresh helpers."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import sys
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Tuple

import requests

from logging_setup import patch_fyers_sdk_logging

logger = logging.getLogger(__name__)

REFRESH_URL = "https://api-t1.fyers.in/api/v3/validate-refresh-token"

from fyers_apiv3.fyersModel import FyersModel, SessionModel

patch_fyers_sdk_logging()


def _env_path() -> Path:
    return Path(__file__).resolve().parent / ".env"


def token_expiry(access_token: str) -> Optional[datetime]:
    """Expiry (UTC) from the access token's JWT ``exp`` claim, decoded locally without a network call."""
    token = (access_token or "").strip().split(":")[-1]
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        return datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc)
    except (ValueError, KeyError, TypeError):
        return None


def token_status(access_token: str, now: Optional[datetime] = None) -> dict:
    """{'expires_at': iso|None, 'hours_left': float|None, 'expired': bool|None}."""
    exp = token_expiry(access_token)
    if exp is None:
        return {"expires_at": None, "hours_left": None, "expired": None}
    now = now or datetime.now(timezone.utc)
    hours = (exp - now).total_seconds() / 3600
    return {"expires_at": exp.isoformat(), "hours_left": round(hours, 2), "expired": hours <= 0}


class TokenReminder:
    """Telegram reminder when the Fyers token is expired, rejected or about to expire.

    Sends at most one message per token per reason, so an hourly check doesn't spam.
    """

    def __init__(self, notify: Callable[[str], None], get_token: Callable[[], str],
                 validate: Optional[Callable[[str], bool]] = None, warn_hours: float = 12.0):
        self.notify = notify
        self.get_token = get_token
        self.validate = validate
        self.warn_hours = warn_hours
        self._sent: set = set()

    def check(self, now: Optional[datetime] = None) -> Optional[str]:
        token = self.get_token() or ""
        status = token_status(token, now)
        key, msg = None, None
        if not token:
            key, msg = "missing", "⚠️ No Fyers access token configured. Run `python auth_fyers.py`."
        elif status["expired"]:
            key, msg = "expired", "🔴 Fyers access token has EXPIRED. Run `python auth_fyers.py` and restart the bot."
        elif status["hours_left"] is not None and status["hours_left"] <= self.warn_hours:
            local = datetime.fromisoformat(status["expires_at"]).astimezone().strftime("%d-%b %H:%M")
            key, msg = "soon", (f"⏰ Fyers access token expires at {local} ({status['hours_left']:.1f} h). "
                                "Run `python auth_fyers.py` before the market opens.")
        elif self.validate is not None and not self.validate(token):
            key, msg = "rejected", "🔴 Fyers rejected the access token. Run `python auth_fyers.py` and restart."
        if key is None:
            return None
        fingerprint = (key, token[-12:])
        if fingerprint in self._sent:
            return None
        self._sent.add(fingerprint)
        self.notify(msg)
        return msg


def _load_token(client_id: str, access_token: str) -> bool:
    if not client_id or not access_token:
        return False
    try:
        client = FyersModel(client_id=client_id, token=access_token, log_path="", is_async=False)
        resp = client.market_status()
        # A rate-limit reply means Fyers accepted the token but is throttling the app.
        return resp.get("s") == "ok" or "limit" in str(resp.get("message", "")).lower()
    except Exception:
        return False


def validate_fyers_token(client_id: str, access_token: str) -> bool:
    """Return True only when FYERS accepts the current access token."""
    return _load_token(client_id, access_token)


def _build_session(client_id: str, secret_key: str, redirect_uri: str) -> SessionModel:
    return SessionModel(
        client_id=client_id,
        secret_key=secret_key,
        redirect_uri=redirect_uri,
        response_type="code",
        grant_type="authorization_code",
    )


def _save_env(key: str, value: str) -> None:
    env_path = _env_path()
    if not env_path.exists():
        raise FileNotFoundError(f".env not found at {env_path}")

    lines = env_path.read_text(encoding="utf-8").splitlines()
    updated = False
    out_lines = []
    for line in lines:
        if line.startswith(f"{key}="):
            out_lines.append(f"{key}={value}")
            updated = True
        else:
            out_lines.append(line)
    if not updated:
        out_lines.append(f"{key}={value}")
    env_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _save_token(access_token: str) -> None:
    _save_env("FYERS_ACCESS_TOKEN", access_token)


def _store_tokens(response: dict) -> str:
    """Persist and publish the access token (and refresh token, when issued) from a Fyers token reply."""
    access_token = response["access_token"]
    _save_token(access_token)
    os.environ["FYERS_ACCESS_TOKEN"] = access_token
    refresh_token = response.get("refresh_token")
    if refresh_token:
        _save_env("FYERS_REFRESH_TOKEN", refresh_token)
        os.environ["FYERS_REFRESH_TOKEN"] = refresh_token
    return access_token


def _app_id_hash(client_id: str, secret_key: str) -> str:
    return hashlib.sha256(f"{client_id}:{secret_key}".encode()).hexdigest()


def refresh_with_refresh_token(client_id: str, secret_key: str, refresh_token: str,
                               pin: str) -> Tuple[Optional[dict], str]:
    """Exchange the 15-day refresh token + trading PIN for a new access token without a browser.

    Returns (response, "") on success, else (None, reason). The PIN is never logged.
    """
    client_id, secret_key = _clean(client_id), _clean(secret_key)
    refresh_token, pin = _clean(refresh_token), _clean(pin)
    missing = [name for name, value in (("FYERS_CLIENT_ID", client_id), ("FYERS_SECRET_KEY", secret_key),
                                        ("FYERS_REFRESH_TOKEN", refresh_token), ("FYERS_PIN", pin)) if not value]
    if missing:
        return None, f"missing {', '.join(missing)}"
    try:
        resp = requests.post(
            REFRESH_URL,
            json={"grant_type": "refresh_token", "appIdHash": _app_id_hash(client_id, secret_key),
                  "refresh_token": refresh_token, "pin": pin},
            timeout=20,
        ).json()
    except (requests.RequestException, ValueError) as exc:
        return None, f"request failed: {exc.__class__.__name__}"
    if resp.get("s") == "ok" and resp.get("access_token"):
        return resp, ""
    return None, str(resp.get("message") or resp)[:200]


def auto_refresh_token(cfg, force: bool = False) -> Tuple[bool, str]:
    """Renew the access token from the stored refresh token. Returns (renewed, message).

    Skips the call when the current token is still valid for more than an hour, unless forced.
    """
    current = os.getenv("FYERS_ACCESS_TOKEN") or cfg.FYERS_ACCESS_TOKEN
    status = token_status(current)
    if not force and status["expired"] is False and status["hours_left"] > 1:
        return False, "token still valid"
    resp, reason = refresh_with_refresh_token(
        cfg.FYERS_CLIENT_ID, cfg.FYERS_SECRET_KEY,
        os.getenv("FYERS_REFRESH_TOKEN", ""), os.getenv("FYERS_PIN", ""))
    if resp is None:
        return False, reason
    access_token = _store_tokens(resp)
    cfg.FYERS_ACCESS_TOKEN = access_token
    try:
        from data.fyers_client import FyersClient
        FyersClient.update_all_tokens(access_token)
    except ImportError:
        pass
    return True, "token refreshed"


class AutoRefresher:
    """Scheduled job: renew the token before it lapses and alert (once per reason) if that fails."""

    REFRESH_WARN_HOURS = 48

    def __init__(self, cfg, notify: Callable[[str], None]):
        self.cfg = cfg
        self.notify = notify
        self._alerted: set = set()

    def _alert(self, key: str, msg: str) -> None:
        if key not in self._alerted:
            self._alerted.add(key)
            self.notify(msg)

    def run(self) -> Optional[bool]:
        renewed, message = auto_refresh_token(self.cfg)
        if renewed:
            logger.info("Fyers access token renewed automatically")
            self._alerted.clear()
        elif message != "token still valid":
            logger.warning("Fyers auto-refresh failed: %s", message)
            self._alert(f"fail:{message}", f"🔴 Fyers auto-refresh failed ({message}). "
                                           "Run `python auth_fyers.py` to log in again.")
            return False
        refresh_left = token_status(os.getenv("FYERS_REFRESH_TOKEN", ""))["hours_left"]
        if refresh_left is not None and 0 < refresh_left <= self.REFRESH_WARN_HOURS:
            self._alert(f"refresh-soon:{int(refresh_left // 24)}",
                        f"⏰ Fyers refresh token expires in {refresh_left:.0f} h — "
                        "run `python auth_fyers.py` once to renew the 15-day login.")
        return True if renewed else None


def _clean(value: Optional[str]) -> str:
    """Drop stray whitespace and wrapping quotes copied along with a credential."""
    return (value or "").strip().strip("\"'").strip()


def refresh_fyers_token_interactive(client_id: str, secret_key: str, redirect_uri: str) -> Tuple[bool, Optional[str]]:
    """Open the FYERS auth page, accept a fresh redirect/auth_code, and save the new access token."""
    client_id, secret_key, redirect_uri = _clean(client_id), _clean(secret_key), _clean(redirect_uri)
    missing = [name for name, value in (("FYERS_CLIENT_ID", client_id), ("FYERS_SECRET_KEY", secret_key),
                                        ("FYERS_REDIRECT_URI", redirect_uri)) if not value]
    if missing:
        print(f"[ERR] Set {', '.join(missing)} in .env before logging in.")
        return False, None
    print(f"Using Fyers app {client_id} (secret key: {len(secret_key)} characters)")

    session = _build_session(client_id, secret_key, redirect_uri)
    auth_url = session.generate_authcode()
    print(f"\nOpen this URL in your browser:\n{auth_url}\n")
    webbrowser.open(auth_url)

    print("After login, paste the FULL redirect URL here.")
    print("  Example: https://127.0.0.1/?s=ok&code=200&auth_code=eyJ...")
    raw = input("\nPaste redirect URL or auth_code: ").strip()

    if raw.startswith("http"):
        match = re.search(r"auth_code=([^&\s]+)", raw)
        if not match:
            print("[ERR] Could not find auth_code in URL")
            return False, None
        auth_code = match.group(1)
    else:
        auth_code = raw

    print(f"Extracted auth_code (first 30 chars): {auth_code[:30]}...")
    session.set_token(auth_code)
    response = session.generate_token()

    if response.get("s") == "ok":
        access_token = _store_tokens(response)
        print("[OK] Token received and saved to .env"
              + (" (refresh token saved: auto-renewal enabled once FYERS_PIN is set)"
                 if response.get("refresh_token") else ""))
        return True, access_token

    print(f"[ERR] Fyers API returned: {response}")
    if response.get("code") == -5:
        print(
            f"  Fyers rejected the secret key for app {client_id}. Copy the Secret ID of THIS app from\n"
            "  myapi.fyers.in > Dashboard > your app into FYERS_SECRET_KEY in .env (no quotes or spaces),\n"
            "  then run again. Each login code works once, so you will need to log in again."
        )
    return False, None


def ensure_fyers_token(cfg, interactive: bool = True) -> bool:
    """Validate the current token; if invalid, renew it from the refresh token, then (if interactive) by login."""
    if validate_fyers_token(cfg.FYERS_CLIENT_ID, cfg.FYERS_ACCESS_TOKEN):
        return True

    renewed, message = auto_refresh_token(cfg, force=True)
    if renewed and validate_fyers_token(cfg.FYERS_CLIENT_ID, cfg.FYERS_ACCESS_TOKEN):
        print("[OK] Access token renewed automatically from the refresh token")
        return True
    print(f"[INFO] Automatic renewal unavailable: {message}")

    if not interactive:
        return False

    ok, access_token = refresh_fyers_token_interactive(
        cfg.FYERS_CLIENT_ID,
        cfg.FYERS_SECRET_KEY,
        cfg.FYERS_REDIRECT_URI,
    )
    if ok and access_token:
        cfg.FYERS_ACCESS_TOKEN = access_token
        return True
    return False
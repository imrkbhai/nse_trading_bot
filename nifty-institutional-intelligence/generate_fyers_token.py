"""One-time Fyers OAuth flow to generate a daily access token."""
from pathlib import Path
from fyers_apiv3 import fyersModel
from src.config.settings import Config


def main():
    if not (Config.FYERS_CLIENT_ID and Config.FYERS_SECRET_KEY):
        raise SystemExit("Set FYERS_CLIENT_ID and FYERS_SECRET_KEY in .env")

    session = fyersModel.SessionModel(
        client_id=Config.FYERS_CLIENT_ID,
        secret_key=Config.FYERS_SECRET_KEY,
        redirect_uri=Config.FYERS_REDIRECT_URI,
        response_type="code",
        grant_type="authorization_code",
    )

    print("\n1) Open this URL in your browser and log in:\n")
    print(session.generate_authcode())
    print("\n2) After login you are redirected. Copy the auth_code from the URL.\n")

    auth_code = input("Paste the auth_code here: ").strip()
    session.set_token(auth_code)
    response = session.generate_token()

    token = response.get("access_token")
    if not token:
        raise SystemExit(f"Token generation failed: {response}")

    _update_env(token)
    print("\nAccess token saved to .env")


def _update_env(token):
    env = Path(".env")
    lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    lines = [ln for ln in lines if not ln.startswith("FYERS_ACCESS_TOKEN=")]
    lines.append(f"FYERS_ACCESS_TOKEN={token}")
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

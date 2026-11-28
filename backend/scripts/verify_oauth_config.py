"""VANTYX Google OAuth Configuration Verifier.

Safely audits and verifies that Google OAuth client credentials and redirect URIs
are correctly loaded from the environment/.env without ever exposing or printing secrets.
"""

import sys
from app.core.config import settings
from app.modules.discovery.creator_oauth_service import CreatorOAuthService


def verify_oauth_configuration():
    print("=" * 60)
    print("VANTYX — Google OAuth Configuration Audit (Zero Leakage)")
    print("=" * 60)

    client_id, client_secret, redirect_uri = CreatorOAuthService.get_oauth_client_config()

    # 1. Client ID Inspection
    if not client_id:
        print("[!] GOOGLE_CLIENT_ID: NOT SET (Empty or missing from .env)")
    else:
        is_google_format = client_id.endswith(".apps.googleusercontent.com")
        masked_id = (
            f"{client_id[:8]}...{client_id[-24:]}"
            if len(client_id) > 32
            else "Configured (Masked)"
        )
        print(f"[+] GOOGLE_CLIENT_ID: Configured ({masked_id})")
        if not is_google_format:
            print("    [WARNING] Client ID does not end with standard '.apps.googleusercontent.com'")

    # 2. Client Secret Inspection (NEVER PRINT VALUE)
    if not client_secret:
        print("[!] GOOGLE_CLIENT_SECRET: NOT SET (Empty or missing from .env)")
    else:
        secret_len = len(client_secret)
        print(f"[+] GOOGLE_CLIENT_SECRET: Configured (Length: {secret_len} chars, Value Hidden)")
        if secret_len < 16:
            print("    [WARNING] Client secret appears unusually short")

    # 3. Redirect URI Inspection
    expected_uri = "http://localhost:8000/api/v1/discovery/creators/oauth/callback"
    print(f"[+] REDIRECT_URI: {redirect_uri}")
    if redirect_uri != expected_uri:
        print(f"    [NOTE] Redirect URI differs from backend default: {expected_uri}")

    # 4. Summary Status
    print("-" * 60)
    if client_id and client_secret:
        print("[SUCCESS] Google OAuth client configuration is fully loaded and ready.")
        return 0
    else:
        print("[PENDING] Google OAuth credentials are not fully configured yet.")
        return 1


if __name__ == "__main__":
    sys.exit(verify_oauth_configuration())

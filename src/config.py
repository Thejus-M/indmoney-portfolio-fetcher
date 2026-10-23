"""Paths and settings for the INDmoney portfolio fetcher.

There is no username or password here, and none in .env. INDmoney's MCP
server authenticates with OAuth 2.1: you sign in once in a browser
(`bin/indmoney-login`), the server hands back a refresh token, and every
later run renews itself from that token with no browser and no prompt.
The token lives in secrets/oauth.json, mode 0600, git-ignored.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# The MCP endpoint. Its OAuth metadata (authorize / token / register) is
# discovered from it at runtime, so this is the only URL worth setting.
MCP_URL = os.environ.get("INDMONEY_MCP_URL", "https://mcp.indmoney.com/mcp")

# Both scopes the server advertises. market:read is what turns a holding's
# stale closing price into today's.
SCOPES = os.environ.get("INDMONEY_SCOPES", "portfolio:read market:read")

OUTPUT_DIR = PROJECT_ROOT / "output"
SECRETS_DIR = PROJECT_ROOT / "secrets"
TOKEN_PATH = SECRETS_DIR / "oauth.json"

# Where the browser comes back to after you approve the consent screen.
# A fixed port, because it is registered with the server as a redirect URI
# and a random one would mean re-registering the client on every login.
CALLBACK_HOST = os.environ.get("INDMONEY_CALLBACK_HOST", "127.0.0.1")
CALLBACK_PORT = int(os.environ.get("INDMONEY_CALLBACK_PORT", "7391"))
REDIRECT_URI = f"http://{CALLBACK_HOST}:{CALLBACK_PORT}/callback"

CLIENT_NAME = "omarchy transactions widget"

# How long the one-time login waits for you to finish in the browser.
LOGIN_TIMEOUT = float(os.environ.get("INDMONEY_LOGIN_TIMEOUT", "300"))

# Per-user rate limits apply, and the market-data tools cap at 10
# instruments a call. Enrichment is the only part that fans out, so it is
# the only part with a switch.
ENRICH = os.environ.get("INDMONEY_ENRICH", "1") == "1"
ENRICH_BATCH = 10


def ensure_output_dir() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def ensure_secrets_dir() -> None:
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    SECRETS_DIR.chmod(0o700)

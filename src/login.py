"""One-time INDmoney sign-in: bin/indmoney-login

Opens INDmoney's own sign-in page in a browser. Mobile number, OTP and
MPIN are typed there, on their domain — this project never sees them and
never stores them. What comes back is an OAuth refresh token, saved to
secrets/oauth.json (mode 0600), which every later fetch renews from
without a browser.

Run it again whenever a fetch says "sign in again": the session has
expired, or you revoked access from INDmoney's settings.
"""
from __future__ import annotations

import asyncio
import sys

from . import auth, config, mcp_client
from .guard import Cancelled, FetchError


async def _login() -> int:
    config.ensure_secrets_dir()
    print(f"Signing in to {config.MCP_URL}")
    print(f"The browser will come back to {config.REDIRECT_URI}\n")
    async with mcp_client.connect(interactive=True) as client:
        names = await mcp_client.tool_names(client)
    print(f"\nSigned in. Token saved to {config.TOKEN_PATH} (mode 0600).")
    print(f"{len(names)} tools available:")
    for name in sorted(names):
        print(f"  {name}")
    print("\nFetch with: bin/indmoney-fetch")
    return 0


def main() -> int:
    try:
        return asyncio.run(_login())
    except Cancelled as exc:
        print(f"cancelled: {exc}", file=sys.stderr)
        return 143
    except FetchError as exc:
        print(f"ERROR: {exc.message}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("cancelled", file=sys.stderr)
        return 143


if __name__ == "__main__":
    sys.exit(main())

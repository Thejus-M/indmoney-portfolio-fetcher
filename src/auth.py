"""OAuth for INDmoney's MCP server, with the token kept on disk.

The server advertises dynamic client registration, PKCE (S256) and the
refresh_token grant, so the flow splits cleanly in two:

  * `bin/indmoney-login`, once — registers this machine as a client, opens
    a browser at INDmoney's own sign-in page (mobile, OTP, MPIN are typed
    there, never here), catches the redirect on 127.0.0.1 and saves the
    tokens.
  * every fetch after that — reads the saved refresh token and renews
    silently. No browser, no prompt, nothing to type.

Both the tokens and the client registration are saved: without the
registration the SDK registers a fresh client on every run, and the server
would accumulate one per fetch.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from pydantic import AnyUrl

from . import config
from .guard import ActionNeeded, Cancelled

SIGN_IN_HINT = "Sign in once: bin/indmoney-login (or .venv/bin/python -m src.login)"


class FileTokenStorage:
    """The SDK's TokenStorage protocol over one JSON file, mode 0600.

    Written the same way guard.atomic_write_text writes everything else —
    temp file then rename — so a crash mid-write cannot leave a truncated
    token file that would force a new browser login.
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path or config.TOKEN_PATH)

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        config.ensure_secrets_dir()
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp)
            raise

    async def get_tokens(self) -> OAuthToken | None:
        raw = self._load().get("tokens")
        return OAuthToken.model_validate(raw) if raw else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        data = self._load()
        data["tokens"] = tokens.model_dump(mode="json")
        # When the access token dies, as a wall-clock time. The SDK keeps
        # that in memory only, so without it here every run after the
        # first hour would look valid, be rejected, and fall back to the
        # browser -- see provider() below.
        data["expires_at"] = (time.time() + tokens.expires_in) if tokens.expires_in else None
        self._save(data)

    def expires_at(self) -> float | None:
        value = self._load().get("expires_at")
        return float(value) if isinstance(value, (int, float)) else None

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        raw = self._load().get("client_info")
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        data = self._load()
        data["client_info"] = client_info.model_dump(mode="json")
        self._save(data)


def have_token(path: Path | None = None) -> bool:
    """True when a previous login left something to refresh from."""
    storage = FileTokenStorage(path)
    return bool(storage._load().get("tokens"))


# --- the browser half, used by src/login.py only ----------------------------

_PAGE = (b"<!doctype html><meta charset=utf-8><title>INDmoney</title>"
         b"<body style='font:16px system-ui;padding:3rem'>"
         b"<p>Signed in. You can close this tab and go back to the terminal.</p>")


class _CallbackHandler(BaseHTTPRequestHandler):
    result: dict | None = None

    def do_GET(self):  # noqa: N802  (the stdlib's spelling)
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.rstrip("/") not in ("/callback", ""):
            self.send_error(404)
            return
        params = urllib.parse.parse_qs(parsed.query)
        type(self).result = {k: v[0] for k, v in params.items()}
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(_PAGE)))
        self.end_headers()
        self.wfile.write(_PAGE)

    def log_message(self, *_args):
        """Silent: the query string carries the authorization code."""


async def _open_browser(authorization_url: str) -> None:
    print("\nOpening INDmoney's sign-in page. If nothing opens, paste this:\n")
    print(f"  {authorization_url}\n", flush=True)
    with suppress(Exception):
        webbrowser.open(authorization_url)


async def _wait_for_callback() -> AuthorizationCodeResult:
    """One request on 127.0.0.1, then the server is gone again."""
    handler = type("_OneShot", (_CallbackHandler,), {"result": None})
    server = HTTPServer((config.CALLBACK_HOST, config.CALLBACK_PORT), handler)
    server.timeout = config.LOGIN_TIMEOUT
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    thread.join(config.LOGIN_TIMEOUT)
    server.server_close()

    result = handler.result
    if not result:
        raise Cancelled("The sign-in was not finished in time.")
    if "error" in result:
        raise ActionNeeded(f"INDmoney refused the sign-in: {result.get('error_description', result['error'])}")
    if "code" not in result or "state" not in result:
        raise ActionNeeded("The redirect carried no authorization code.")
    return AuthorizationCodeResult(code=result["code"], state=result["state"], iss=result.get("iss"))


async def _refuse_browser(authorization_url: str) -> None:
    """An unattended fetch must fail fast, not sit waiting for a browser
    nobody is looking at. ActionNeeded is the type guard.run_main already
    treats as "the user has to do something", exit code 2, never retried.
    """
    raise ActionNeeded(f"INDmoney wants a fresh sign-in. {SIGN_IN_HINT}")


def provider(interactive: bool, storage: FileTokenStorage | None = None) -> OAuthClientProvider:
    """`interactive=True` may open a browser; False never will."""
    storage = storage or FileTokenStorage()
    client = OAuthClientProvider(
        server_url=config.MCP_URL,
        client_metadata=OAuthClientMetadata(
            client_name=config.CLIENT_NAME,
            redirect_uris=[AnyUrl(config.REDIRECT_URI)],
            scope=config.SCOPES,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
        ),
        storage=storage,
        redirect_handler=_open_browser if interactive else _refuse_browser,
        callback_handler=_wait_for_callback,
    )

    # Tell the provider when the saved access token dies.
    #
    # The SDK tracks that in `context.token_expiry_time`, which it only
    # ever sets from a token response it saw itself. A process that loads
    # a token from disk therefore starts with None, and is_token_valid()
    # reads None as "no known expiry, so it is fine" -- so it sends an
    # hour-old token, the server answers 401, and the 401 path runs a
    # full authorization rather than a refresh. The refresh token was
    # good the whole time; nothing ever offered it.
    #
    # Reaching into `.context` is reaching into an internal, so it is
    # guarded: a future SDK that drops the attribute loses the
    # optimisation, not the fetch.
    expiry = storage.expires_at()
    context = getattr(client, "context", None)
    if expiry is not None and hasattr(context, "token_expiry_time"):
        context.token_expiry_time = expiry
    return client

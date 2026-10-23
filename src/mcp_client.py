"""Talking to INDmoney's MCP server: connect, list tools, call one, and
get plain Python back.

No agent and no model is involved. MCP here is just a transport with an
OAuth story attached — the same role Playwright plays in the four bank
fetchers, minus the browser.
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

import httpx2
from mcp import Client
from mcp.client.auth import OAuthFlowError
from mcp.client.streamable_http import streamable_http_client

from . import auth, config
from .guard import ActionNeeded, FetchError

# A portfolio pull is several round trips to a server that fans out to
# brokers and AMCs behind it; the read timeout is generous for that reason.
TIMEOUT = httpx2.Timeout(30.0, read=180.0)


@asynccontextmanager
async def connect(interactive: bool = False):
    """Yields a connected `Client`. Raises ActionNeeded when the stored
    token can no longer be refreshed, so the widget shows "sign in again"
    instead of a stale number with no explanation."""
    if not interactive and not auth.have_token():
        raise ActionNeeded(f"Not signed in to INDmoney yet. {auth.SIGN_IN_HINT}")

    oauth = auth.provider(interactive=interactive)
    try:
        async with httpx2.AsyncClient(auth=oauth, timeout=TIMEOUT) as http_client:
            async with Client(streamable_http_client(config.MCP_URL, http_client=http_client)) as client:
                yield client
    except OAuthFlowError as exc:
        raise ActionNeeded(f"INDmoney sign-in failed ({exc}). {auth.SIGN_IN_HINT}") from exc
    except httpx2.HTTPError as exc:
        raise FetchError(f"could not reach {config.MCP_URL}: {type(exc).__name__}") from exc


async def tool_names(client: Client) -> list[str]:
    return [t.name for t in (await client.list_tools()).tools]


async def call(client: Client, name: str, arguments: dict | None = None):
    """One tool call, unwrapped to plain Python.

    Prefers the structured result; falls back to parsing the text blocks,
    which is what a server returns when it predates structured output.
    A tool that reports an error is a failed fetch, not an empty one —
    saving a half-read portfolio would quietly understate net worth.
    """
    result = await client.call_tool(name, arguments or {})
    if result.is_error:
        raise FetchError(f"INDmoney's {name} failed: {_text(result)[:200] or 'no detail given'}")
    if result.structured_content is not None:
        return result.structured_content
    text = _text(result)
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _text(result) -> str:
    return "\n".join(getattr(block, "text", "") for block in (result.content or [])).strip()

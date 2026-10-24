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
    except BaseExceptionGroup as group:
        # The SDK runs the session in an anyio task group, so anything
        # raised inside the `async with` comes back wrapped -- including
        # our own FetchError. Unwrapped here, or guard.run_main's
        # `except FetchError` never matches and a one-line "sign in
        # again" is reported as an unhandled TaskGroup error instead.
        raise _unwrap(group) from None
    except OAuthFlowError as exc:
        raise ActionNeeded(f"INDmoney sign-in failed ({exc}). {auth.SIGN_IN_HINT}") from exc
    except httpx2.HTTPError as exc:
        raise FetchError(f"could not reach {config.MCP_URL}: {type(exc).__name__}") from exc


def _unwrap(error: BaseException) -> BaseException:
    """The first meaningful exception inside nested exception groups.
    Ours first, since that is the one with a message worth showing."""
    flat: list[BaseException] = []

    def walk(exc):
        if isinstance(exc, BaseExceptionGroup):
            for inner in exc.exceptions:
                walk(inner)
        else:
            flat.append(exc)

    walk(error)
    for exc in flat:
        if isinstance(exc, (ActionNeeded, FetchError)):
            return exc
    for exc in flat:
        if isinstance(exc, OAuthFlowError):
            return ActionNeeded(f"INDmoney sign-in failed ({exc}). {auth.SIGN_IN_HINT}")
    return flat[0] if flat else error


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
        raise FetchError(f"INDmoney's {name} failed: {_summarise(_text(result))}")
    if result.structured_content is not None:
        return _unpack(result.structured_content)
    return _unpack(_text(result))


def _unpack(payload):
    """INDmoney answers with its JSON as a string, and wraps it in a
    one-key {"result": ...} envelope, so the useful shape is two layers
    down. Both layers are peeled here rather than in every caller."""
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return None
        try:
            return _unpack(json.loads(text))
        except json.JSONDecodeError:
            return text
    if isinstance(payload, dict) and len(payload) == 1:
        for key in ("result", "data", "response", "output"):
            if key in payload:
                return _unpack(payload[key])
    return payload


def _summarise(text: str) -> str:
    """The server reports a bad call as a pydantic validation dump. The
    first line of that names the field, which is the part worth
    repeating."""
    line = (text or "").strip().splitlines()
    return (line[0][:200] if line else "no detail given")


def _text(result) -> str:
    return "\n".join(getattr(block, "text", "") for block in (result.content or [])).strip()

"""bin/indmoney-probe — what the server actually offers, and what one tool
actually returns.

The vendor's page lists tool names; this prints the live ones with their
argument schemas, and with a tool name it calls it and dumps the raw JSON
to output/probe-<tool>.json. That dump is what normalize.py is written
against, and what the offline tests are built from, so nothing downstream
has to guess at field names.
"""
from __future__ import annotations

import asyncio
import json
import sys

from . import config, mcp_client
from .guard import FetchError


async def _probe(tool: str | None, arguments: dict) -> int:
    async with mcp_client.connect() as client:
        if not tool:
            tools = (await client.list_tools()).tools
            print(f"{len(tools)} tools on {config.MCP_URL}:\n")
            for t in sorted(tools, key=lambda t: t.name):
                required = (t.input_schema or {}).get("required", [])
                props = list((t.input_schema or {}).get("properties", {}))
                print(f"  {t.name}")
                if t.description:
                    print(f"      {t.description.strip().splitlines()[0][:110]}")
                if props:
                    print(f"      args: {', '.join(p + ('*' if p in required else '') for p in props)}")
            return 0

        data = await mcp_client.call(client, tool, arguments)
        config.ensure_output_dir()
        path = config.OUTPUT_DIR / f"probe-{tool}.json"
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        path.chmod(0o600)
        print(json.dumps(data, indent=2, ensure_ascii=False)[:4000])
        print(f"\nFull response written to {path}")
        return 0


def main(argv: list[str]) -> int:
    tool = argv[0] if argv else None
    arguments = json.loads(argv[1]) if len(argv) > 1 else {}
    try:
        return asyncio.run(_probe(tool, arguments))
    except FetchError as exc:
        print(f"ERROR: {exc.message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

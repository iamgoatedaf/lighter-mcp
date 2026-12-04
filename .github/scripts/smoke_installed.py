"""Exercise the installed wheel through the stdio protocol from a clean client."""

import asyncio
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def check_public_cli(root):
    class MarketFeed(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/api/v1/orderBooks":
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(
                b'{"code":200,"order_books":[{"symbol":"ETH","market_id":0,"market_type":"perp"}]}'
            )

    with HTTPServer(("127.0.0.1", 0), MarketFeed) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = dict(
                os.environ, HOME=str(root), LIGHTER_HOST=f"http://127.0.0.1:{server.server_port}"
            )
            env.pop("LIGHTER_MCP_URL", None)
            env.pop("LIGHTER_MCP_CONFIG", None)
            reply = subprocess.check_output(
                [str(Path(sys.executable).with_name("lighter")), "markets", "--search", "ETH"],
                cwd=root,
                env=env,
                timeout=20,
            )
            assert json.loads(reply)["markets"] == [
                {"symbol": "ETH", "market_index": 0, "market_type": "perp"}
            ]
        finally:
            server.shutdown()
            thread.join()


async def main():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        check_public_cli(root)
        config = root / "config.toml"
        config.write_text(
            f"mode='readonly'\nkit_path='{root.as_posix()}'\naudit_log='{root.as_posix()}/audit.jsonl'\n"
        )
        command = Path(sys.executable).with_name("lighter-mcp")
        params = StdioServerParameters(
            command=str(command),
            args=["stdio"],
            env={**os.environ, "LIGHTER_MCP_CONFIG": str(config)},
            cwd=tmp,
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert {
                "lighter_market_quote",
                "lighter_account_snapshot",
                "lighter_order_status",
            } <= names
            assert not any(name.startswith(("lighter_live_", "lighter_funds_")) for name in names)
            print(f"Installed wheel registered {len(names)} read-only tools")


if __name__ == "__main__":
    asyncio.run(main())

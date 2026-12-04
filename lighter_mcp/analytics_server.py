"""Standalone public MCP service. Only public REST reads are registered."""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict, deque
from ipaddress import ip_address
from math import ceil
from time import monotonic
from typing import Annotated, Any, get_args

import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ClientRequest, ToolAnnotations
from pydantic import Field, ValidationError
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse

from .analytics import Analytics, MarketType, Network, Window
from .config import DEPLOYMENTS
from .index_tools import register_index_tools
from .indexer import archive_forever, collect_forever
from .position_index import PositionIndex
from .public_api import BASE_URL, PublicAPI
from .research_tools import register_research

ReadOnly = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
Symbol = Annotated[str, Field(min_length=1, max_length=32)]
Account = Annotated[str, Field(min_length=1, max_length=42)]
PageSize = Annotated[int, Field(ge=1, le=100)]
CohortSize = Annotated[int, Field(ge=1, le=25)]
Cursor = Annotated[str, Field(min_length=1, max_length=1024)]
BROWSER_ORIGINS = ("https://claude.ai", "https://chatgpt.com")
BODY_LIMIT = 65536
HTTP_REQUESTS_PER_MINUTE = 120
CLIENT_METHODS = {
    t.model_fields["method"].default
    for t in get_args(ClientRequest.model_fields["root"].annotation)
}


def rpc_error_for(body):
    try:
        request = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if isinstance(request, list):
        return None, -32600, "Batch requests are unsupported. Send one MCP message per request."
    if (
        isinstance(request, dict)
        and request.get("jsonrpc") == "2.0"
        and type(request.get("id")) in (str, int)
        and isinstance(request.get("method"), str)
        and request["method"] not in CLIENT_METHODS
    ):
        return request["id"], -32601, "Method not found"
    return None


class RpcErrors:
    """Correct two SDK validation errors after the SDK's own HTTP and RPC checks."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/mcp":
            return await self.app(scope, receive, send)
        raw = bytearray()
        correction = None
        start = None

        async def observe():
            nonlocal correction
            msg = await receive()
            chunk = msg.get("body", b"")
            if msg["type"] == "http.request" and len(raw) + len(chunk) <= BODY_LIMIT:
                raw.extend(chunk)
                if not msg.get("more_body"):
                    correction = rpc_error_for(raw)
            return msg

        async def respond(msg):
            nonlocal start
            if correction and msg["type"] == "http.response.start" and msg["status"] in (200, 400):
                start = msg
                return
            if start is not None:
                original, start = start, None
                if not msg.get("more_body") and msg["type"] == "http.response.body":
                    try:
                        reply = json.loads(msg["body"])
                    except ValueError:
                        reply = {}
                    if reply.get("error", {}).get("code") == -32602:
                        rpc_id, code, message = correction
                        return await JSONResponse(
                            {
                                "jsonrpc": "2.0",
                                "id": rpc_id,
                                "error": {"code": code, "message": message},
                            },
                            status_code=original["status"],
                        )(scope, receive, send)
                await send(original)
            await send(msg)

        await self.app(scope, observe, respond)


class HTTPRequestLimit:
    """Count accepted /mcp requests per client over a rolling minute."""

    def __init__(self, app, cloudflared: bool = False):
        self.app = app
        self.cloudflared = cloudflared
        self.windows: OrderedDict[str, deque[float]] = OrderedDict()

    def client_ip(self, request: Request) -> str:
        peer = request.client.host if request.client else "unknown"
        if self.cloudflared and peer in ("127.0.0.1", "::1"):
            addresses = request.headers.getlist("cf-connecting-ip")
            if len(addresses) == 1:
                try:
                    return str(ip_address(addresses[0]))
                except ValueError:
                    pass
        return peer

    def retry_after(self, client: str) -> int:
        now = monotonic()
        cutoff = now - 60
        # Windows are ordered by the last accepted request.
        while self.windows and next(iter(self.windows.values()))[-1] <= cutoff:
            self.windows.popitem(last=False)
        window = self.windows.setdefault(client, deque())
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= HTTP_REQUESTS_PER_MINUTE:
            return max(1, ceil(window[0] - cutoff))
        window.append(now)
        self.windows.move_to_end(client)
        return 0

    @staticmethod
    async def request_id(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > BODY_LIMIT:
                return None
            body.extend(chunk)
        message = json.loads(body)
        if isinstance(message, dict) and type(message.get("id")) in (int, str):
            return message["id"]
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/mcp":
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        retry = self.retry_after(self.client_ip(request))
        if not retry:
            return await self.app(scope, receive, send)
        rpc_id = None
        if request.method == "POST":
            try:
                rpc_id = await asyncio.wait_for(self.request_id(request), timeout=1)
            except (ValueError, RecursionError, ClientDisconnect, asyncio.TimeoutError):
                pass
        response = JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {
                    "code": -32029,
                    "message": "Request limit reached.",
                    "data": {"retry_after_s": retry},
                },
            },
            status_code=429,
            headers={"Retry-After": str(retry)},
        )
        await response(scope, receive, send)


class AnalyticsMCP(FastMCP):
    def streamable_http_app(self, *, cloudflared: bool = False):
        http = super().streamable_http_app()
        http.add_middleware(RpcErrors)
        http.add_middleware(HTTPRequestLimit, cloudflared=cloudflared)
        return http

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        try:
            return await super().call_tool(name, arguments)
        except ToolError as exc:
            cause = exc.__cause__
            if not isinstance(cause, ValidationError):
                raise
            problems = []
            for item in cause.errors(include_url=False, include_input=False):
                field = ".".join(map(str, item["loc"])) or "arguments"
                problems.append(f"{field}: {item['msg']}")
            raise ToolError("Invalid input. " + ". ".join(problems)) from None


def build_app(
    api: PublicAPI,
    public_host: str | None = None,
    *,
    rh_api: PublicAPI | None = None,
    index: PositionIndex | None = None,
) -> FastMCP:
    hosts = ["localhost:*", "127.0.0.1:*", "[::1]:*"]
    origins = ["http://" + host for host in hosts]
    if public_host:
        hosts.append(public_host)
        origins.append("https://" + public_host)
        origins.extend(BROWSER_ORIGINS)
    app = AnalyticsMCP(
        "Lighter Analytics",
        stateless_http=True,
        json_response=True,
        max_request_body_size=BODY_LIMIT,
        transport_security=TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins),
        instructions=(
            "Read-only public Lighter Core and Robinhood mainnet analytics. Cite requested and imported UTC dates for archived results. Cite snapshot times. For positioning, give the "
            "ranking window, checked and requested address counts, and the scope of every total. "
            "For heatmaps and cohorts, state the observed subaccount count, network, observation times and sample scope. Compare venues using one-sided open interest. "
            "Liquidation prices are estimates for observed open positions. Liquidation trades are "
            "executed events. liquidated_side describes the closed perpetual position. "
            "The LLP label identifies the Lighter Liquidity Provider subaccount. "
            "configured_leverage_x is the leverage setting implied by the initial margin percentage."
        ),
    )
    services = {"core-mainnet": Analytics(api)}
    if rh_api is not None:
        services["rh-mainnet"] = Analytics(rh_api)

    @app.tool(annotations=ReadOnly, structured_output=True)
    async def market_overview(
        symbol: Symbol = "BTC", market_type: MarketType = "perp", network: Network = "core-mainnet"
    ) -> dict[str, Any]:
        """Get active spot or perpetual prices, volume, book and fills, plus available perp metrics."""
        return await services[network].overview(symbol, market_type)

    @app.tool(annotations=ReadOnly, structured_output=True)
    async def recent_liquidations(
        symbol: Symbol | None = None,
        limit: PageSize = 20,
        cursor: Cursor | None = None,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Read executed liquidation trades newest first, across markets or for one perpetual."""
        return await services[network].liquidations(symbol, limit, cursor)

    @app.tool(annotations=ReadOnly, structured_output=True)
    async def account_positions(
        account: Account,
        symbol: Symbol | None = None,
        include_spot: bool = False,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Get open positions by L1 address (all subaccounts) or decimal account index as a string."""
        return await services[network].positions(account, symbol, include_spot)

    @app.tool(annotations=ReadOnly, structured_output=True)
    async def top_trader_positioning(
        symbol: Symbol = "BTC",
        window: Window = "30d",
        limit: CohortSize = 25,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Current long/short USD and nearest liquidation estimates for the top L1 addresses by period PnL."""
        return await services[network].positioning(symbol, window, limit)

    register_research(app, services, ReadOnly, index)
    register_index_tools(app, services, ReadOnly, index)

    @app.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "network": "core-mainnet", "networks": list(services)})

    return app


async def serve(
    host: str,
    port: int,
    public_host: str | None,
    stdio: bool,
    index_path=None,
    collect=False,
    *,
    cloudflared: bool = False,
) -> None:
    async with (
        httpx.AsyncClient(base_url=BASE_URL, timeout=8, trust_env=False) as client,
        httpx.AsyncClient(
            base_url=DEPLOYMENTS["rh-mainnet"] + "/api/v1/", timeout=8, trust_env=False
        ) as rh_client,
    ):
        api = PublicAPI(client)
        rh_api = PublicAPI(rh_client, "rh-mainnet")
        index = PositionIndex(index_path) if index_path else None
        tasks = []
        if collect:
            if not index:
                raise ValueError("--collect requires --index-db PATH.")
            services = {a.network: Analytics(a) for a in (api, rh_api)}
            for net in services:
                tasks.extend(
                    [
                        asyncio.create_task(collect_forever(index, services, net)),
                        asyncio.create_task(archive_forever(index, net)),
                    ]
                )
        try:
            app = build_app(api, public_host, rh_api=rh_api, index=index)
            if stdio:
                await app.run_stdio_async()
            else:
                http = app.streamable_http_app(cloudflared=cloudflared)
                if public_host:
                    http = CORSMiddleware(
                        http,
                        allow_origins=list(BROWSER_ORIGINS),
                        allow_methods=["GET", "POST", "DELETE"],
                        allow_headers=[
                            "MCP-Protocol-Version",
                            "MCP-Session-Id",
                            "Last-Event-ID",
                            "Authorization",
                        ],
                        expose_headers=["MCP-Session-Id", "Retry-After"],
                    )
                config = uvicorn.Config(
                    http, host=host, port=port, limit_concurrency=64, proxy_headers=False
                )
                await uvicorn.Server(config).serve()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(api.close(), rh_api.close())


def run(args) -> None:
    try:
        asyncio.run(
            serve(
                args.host,
                args.port,
                args.public_host,
                args.stdio,
                args.index_db,
                args.collect,
                cloudflared=args.cloudflared,
            )
        )
    except KeyboardInterrupt:
        pass  # The async context has already closed the upstream client.

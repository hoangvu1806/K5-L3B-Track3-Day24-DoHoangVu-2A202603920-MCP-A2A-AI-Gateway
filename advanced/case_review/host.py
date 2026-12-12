"""A minimal MCP Apps host for the demo (stands in for ext-apps ``examples/basic-host``).

The browser page (host.html) plays the host role of the MCP Apps protocol: it renders the
``ui://`` resource in a sandboxed iframe and speaks JSON-RPC over ``postMessage`` with it. This
Python side is the MCP client: it connects in-process to the ``case-review`` server and relays
``tools/call``. It enforces ``_meta.ui.visibility`` so the "model" cannot call app-only tools.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from .server import REVIEW_URI, build_server

HOST_HTML = Path(__file__).with_name("host.html")
CALLERS = ("model", "app")


def build_host(root: Path, *, flags_path: Path | None = None) -> Starlette:
    server = build_server(root, flags_path=flags_path)
    state: dict[str, Any] = {}

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with Client(server) as client:
            listed = await client.list_tools()
            state["client"] = client
            state["visibility"] = {
                tool.name: ((tool.meta or {}).get("ui") or {}).get("visibility") or list(CALLERS)
                for tool in listed.tools
            }
            yield

    async def index(_: Request) -> FileResponse:
        return FileResponse(HOST_HTML, media_type="text/html; charset=utf-8")

    async def ui(_: Request) -> JSONResponse:
        result = await state["client"].read_resource(REVIEW_URI)
        content = result.contents[0]
        return JSONResponse({"uri": REVIEW_URI, "mimeType": content.mime_type,
                             "html": content.text})

    async def tools(_: Request) -> JSONResponse:
        return JSONResponse({"visibility": state["visibility"]})

    async def call(request: Request) -> JSONResponse:
        body = await request.json()
        name, caller = body.get("name"), body.get("caller")
        arguments = body.get("arguments") or {}
        allowed = state["visibility"].get(name)
        if allowed is None:
            return JSONResponse({"error": f"unknown tool {name!r}"}, status_code=404)
        if caller not in CALLERS or caller not in allowed:
            return JSONResponse(
                {"error": f"tool {name} is not visible to {caller!r} (visibility={allowed})"},
                status_code=403,
            )
        result = await state["client"].call_tool(name, arguments)
        return JSONResponse(result.model_dump(mode="json", by_alias=True, exclude_none=True))

    return Starlette(
        routes=[
            Route("/", index),
            Route("/api/ui", ui),
            Route("/api/tools", tools),
            Route("/api/call", call, methods=["POST"]),
        ],
        lifespan=lifespan,
    )

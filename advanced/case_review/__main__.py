"""Run the case-review MCP server.

    python -m advanced.case_review serve [--port 3001]  # Streamable HTTP /mcp, any MCP Apps host
    python -m advanced.case_review stdio                # stdio, for desktop hosts
    python -m advanced.case_review host [--port 8765]   # built-in demo host in the browser
"""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m advanced.case_review")
    parser.add_argument("mode", choices=["serve", "stdio", "host"])
    parser.add_argument("--root", default=".", help="repository root with outputs/ and traces/")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    root = Path(args.root).resolve()

    if args.mode == "host":
        from .host import build_host

        port = args.port or 8765
        print(f"case-review demo host: http://{args.host}:{port}/")
        uvicorn.run(build_host(root), host=args.host, port=port, log_level="warning")
        return

    from .server import build_server

    server = build_server(root)
    if args.mode == "stdio":
        server.run("stdio")
        return
    port = args.port or 3001
    print(f"case-review MCP server: http://{args.host}:{port}/mcp")
    uvicorn.run(server.streamable_http_app(), host=args.host, port=port, log_level="warning")


if __name__ == "__main__":
    main()

"""Run the AG-UI web app against the real Evidence Gateway configured in .env.

    day24 mock-server --fault-rate 0.05      # other terminal
    python -m advanced.agui [--port 8000]    # then open http://127.0.0.1:8000/
"""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from student_agent.cases import load_case_set
from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway

from .app import AgentService, build_app


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m advanced.agui")
    parser.add_argument("--root", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    root = Path(args.root).resolve()

    settings = Settings.load(root)
    contracts = Contracts(root / "contracts" / "schemas")
    case_set = load_case_set(root)

    def source_factory():  # one MCP session per investigation
        return connect_gateway(settings.mcp_endpoint, settings.team_api_key, contracts)

    service = AgentService(
        cases=case_set.cases,
        source_factory=source_factory,
        # Kept apart from traces/trace.jsonl, which is the graded submission trace.
        trace_path=root / "traces" / "agui-trace.jsonl",
        contracts=contracts,
    )
    print(f"AG-UI app: http://{args.host}:{args.port}/  (evidence: {settings.mcp_endpoint})")
    uvicorn.run(build_app(service), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()

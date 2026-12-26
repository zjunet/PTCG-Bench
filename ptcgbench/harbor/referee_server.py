"""PTCG Harbor Single-Agent Referee Server exposing REST (for CLI) and MCP Streamable HTTP.

Mounts the exact same seat REST/MCP protocol (`ptcgbench.harbor.protocol`) as
the Two-Seat Arena server, backed by one local `PTCGIndexedSession` daemon.
"""

from __future__ import annotations

import os
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from ptcg.core.enums import PlayerId

from ptcgbench.harbor.arena_session import TwoSeatMatch
from ptcgbench.harbor.protocol import (
    MCP_DECK_BUILD_TOOLS,
    MCP_PROTOCOL_VERSION,
    MCP_TOOLS,
    ActRequest,
    SubmitDeckRequest,
    handle_mcp_jsonrpc,
    jsonrpc_error as _jsonrpc_error,
    jsonrpc_result as _jsonrpc_result,
    register_seat_rest_routes,
)
from ptcgbench.harbor.session import GameSessionConfig, PTCGIndexedSession

__all__ = [
    "ActRequest",
    "MCP_DECK_BUILD_TOOLS",
    "MCP_PROTOCOL_VERSION",
    "MCP_TOOLS",
    "SubmitDeckRequest",
    "_jsonrpc_error",
    "_jsonrpc_result",
    "create_app",
    "main",
]


def create_app(session: PTCGIndexedSession | None = None) -> FastAPI:
    """Create the FastAPI app hosting unified REST + MCP endpoints for one local game."""
    game_session = session or PTCGIndexedSession(GameSessionConfig.from_env())
    app = FastAPI(title="PTCG Harbor Referee", version="1.0.0")
    app.state.session = game_session

    def _resolve_target(_request: Request) -> tuple[TwoSeatMatch, PlayerId]:
        return game_session.match, game_session.agent_player_id

    @app.get("/health")
    def health() -> dict[str, Any]:
        outcome = game_session.get_outcome()
        return {
            "status": "ok",
            "phase": outcome["phase"],
            "deck_build_mode": outcome["deck_build_mode"],
            "game_over": outcome["finished"],
            "turn_number": outcome["turn_number"],
        }

    register_seat_rest_routes(app, prefix="", resolve_target=_resolve_target)

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(_jsonrpc_error(None, -32700, "Parse error"), status_code=400)
        return await run_in_threadpool(
            handle_mcp_jsonrpc,
            game_session.match,
            game_session.agent_player_id,
            body,
            server_name="ptcg-harbor-referee",
        )

    @app.delete("/mcp")
    def mcp_delete() -> Response:
        return Response(status_code=200)

    return app


def main() -> None:
    host = os.environ.get("PTCG_HOST", "127.0.0.1")
    port = int(os.environ.get("PTCG_PORT", "8765"))
    app = create_app()
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()

"""PTCG Harbor Referee Server exposing both REST (for CLI) and MCP Streamable HTTP.

Intended to run as a privileged daemon inside the Harbor task container while
the evaluated agent interacts exclusively through the exposed HTTP/MCP interface.
"""

from __future__ import annotations

import os
from typing import Any

import uvicorn
from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from ptcgbench.harbor.session import GameSessionConfig, PTCGIndexedSession

MCP_PROTOCOL_VERSION = "2025-03-26"

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "ptcg_get_state",
        "description": (
            "Get the current Pokemon TCG board state, your hand, recent opponent actions, "
            "and the indexed list of legal actions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "ptcg_act",
        "description": (
            "Execute a legal action by its integer index from available_actions. "
            "Automatically advances opponent turns and forced/hidden prompts, then returns "
            "the updated board state and next legal actions (or GAME OVER)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action_id": {
                    "type": "integer",
                    "description": "Zero-based integer index from Available Actions.",
                }
            },
            "required": ["action_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ptcg_query_card",
        "description": (
            "Look up full card text, attacks, abilities, weakness, resistance, and retreat cost "
            "from the offline card database. Accepts either a card ID (e.g. 'PAF-054', 'OBF-080') "
            "or a card name (e.g. 'Charizard ex', 'Cleffa', 'Manaphy')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {
                    "type": "string",
                    "description": "Card ID (e.g. 'PAF-054') or card name (e.g. 'Charizard ex').",
                }
            },
            "required": ["card_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ptcg_get_deck",
        "description": (
            "View your own starting 60-card decklist with card counts and exact card IDs "
            "(does not reveal current deck order or prized cards)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "ptcg_query_discard",
        "description": "Inspect the discard pile of either 'me' or 'opponent'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "player": {
                    "type": "string",
                    "enum": ["me", "opponent"],
                    "default": "me",
                    "description": "Whose discard pile to inspect.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "ptcg_get_history",
        "description": "Get recent actions taken by you and your opponent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "last_n": {
                    "type": "integer",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Number of most recent events to return.",
                }
            },
            "additionalProperties": False,
        },
    },
]


class ActRequest(BaseModel):
    action_id: int


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _handle_mcp_tool_call(
    session: PTCGIndexedSession, name: str, arguments: dict[str, Any]
) -> tuple[str, bool]:
    if name == "ptcg_get_state":
        payload = session.get_state()
        return payload["rendered"], False

    if name == "ptcg_act":
        if "action_id" not in arguments:
            return "Missing required parameter: action_id", True
        payload = session.act(arguments["action_id"])
        return payload["rendered"], (not payload["ok"])

    if name == "ptcg_query_card":
        card_id = str(arguments.get("card_id", ""))
        res = session.query_card(card_id)
        return res["text"], (not res["ok"])

    if name == "ptcg_get_deck":
        res = session.get_deck()
        return res["text"], False

    if name == "ptcg_query_discard":
        player = str(arguments.get("player", "me"))
        res = session.query_discard(player)
        return res["text"], (not res["ok"])

    if name == "ptcg_get_history":
        last_n = int(arguments.get("last_n", 20))
        res = session.get_history(last_n)
        return res["text"], False

    return f"Unknown tool: {name}", True


def create_app(session: PTCGIndexedSession | None = None) -> FastAPI:
    """Create the FastAPI app hosting REST + MCP endpoints for one locked game."""
    game_session = session or PTCGIndexedSession(GameSessionConfig.from_env())
    app = FastAPI(title="PTCG Harbor Referee", version="1.0.0")
    app.state.session = game_session

    # ------------------------------------------------------------------
    # Health & REST endpoints (for lightweight CLI & Harbor healthcheck)
    # ------------------------------------------------------------------

    @app.get("/health")
    def health() -> dict[str, Any]:
        status = game_session.get_status()
        return {
            "status": "ok",
            "game_over": status["game_over"],
            "turn_number": status["turn_number"],
        }

    @app.get("/api/state")
    def api_state() -> dict[str, Any]:
        return game_session.get_state()

    @app.post("/api/act")
    def api_act(req: ActRequest) -> dict[str, Any]:
        return game_session.act(req.action_id)

    @app.get("/api/card/{card_id:path}")
    def api_card(card_id: str) -> dict[str, Any]:
        return game_session.query_card(card_id)

    @app.get("/api/deck")
    def api_deck() -> dict[str, Any]:
        return game_session.get_deck()

    @app.get("/api/discard/{player}")
    def api_discard(player: str) -> dict[str, Any]:
        return game_session.query_discard(player)

    @app.get("/api/history")
    def api_history(last_n: int = Query(default=20, ge=1, le=200)) -> dict[str, Any]:
        return game_session.get_history(last_n)

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        return game_session.get_status()

    # ------------------------------------------------------------------
    # MCP Streamable HTTP endpoint (JSON-RPC 2.0 over POST /mcp)
    # ------------------------------------------------------------------

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(_jsonrpc_error(None, -32700, "Parse error"), status_code=400)

        if not isinstance(body, dict):
            return JSONResponse(
                _jsonrpc_error(None, -32600, "Invalid JSON-RPC request"), status_code=400
            )

        req_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params") or {}

        # Notifications have no id and expect 202 Accepted with empty body.
        if req_id is None and method.startswith("notifications/"):
            return Response(status_code=202)

        if method == "initialize":
            client_version = params.get("protocolVersion") or MCP_PROTOCOL_VERSION
            return JSONResponse(
                _jsonrpc_result(
                    req_id,
                    {
                        "protocolVersion": client_version,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "ptcg-harbor-referee", "version": "1.0.0"},
                    },
                )
            )

        if method == "ping":
            return JSONResponse(_jsonrpc_result(req_id, {}))

        if method == "tools/list":
            return JSONResponse(_jsonrpc_result(req_id, {"tools": MCP_TOOLS}))

        if method == "tools/call":
            tool_name = params.get("name", "")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                return JSONResponse(
                    _jsonrpc_error(req_id, -32602, "Tool arguments must be an object"),
                    status_code=400,
                )
            text, is_error = _handle_mcp_tool_call(game_session, tool_name, arguments)
            return JSONResponse(
                _jsonrpc_result(
                    req_id,
                    {
                        "content": [{"type": "text", "text": text}],
                        "isError": is_error,
                    },
                )
            )

        return JSONResponse(
            _jsonrpc_error(req_id, -32601, f"Method not found: {method}"),
            status_code=404,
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

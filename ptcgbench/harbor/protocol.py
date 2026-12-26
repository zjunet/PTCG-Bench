"""Unified REST & MCP Streamable HTTP protocol shared by Single-Agent and Two-Seat Arena servers.

Both `referee_server.py` (single-agent local daemon) and `arena_server.py`
(multi-match two-seat host referee) mount the exact same REST endpoints,
query parameters, status codes (200 / 202 waiting), and MCP JSON-RPC tool
definitions through this module.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from ptcg.core.enums import PlayerId

from ptcgbench.harbor.arena_session import TwoSeatMatch

MCP_PROTOCOL_VERSION = "2025-03-26"

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "ptcg_get_state",
        "description": (
            "Get the current Pokemon TCG board state, your hand, recent opponent actions, "
            "and the indexed list of legal actions (or deck-building status if in deck_building phase)."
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

MCP_DECK_BUILD_TOOLS: list[dict[str, Any]] = [
    {
        "name": "ptcg_list_card_pool",
        "description": (
            "Browse all playable cards available in the engine for Standard 60-card deck building. "
            "Optionally filter by category ('all', 'pokemon', 'trainer', 'energy'), "
            "subtype (e.g. 'Basic', 'Stage1', 'Stage2', 'Supporter', 'Item', 'Tool', 'Stadium', "
            "'Basic Energy', 'Special Energy'), or keyword search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": ["all", "pokemon", "trainer", "energy"],
                    "default": "all",
                    "description": "Filter by card category.",
                },
                "subtype": {
                    "type": "string",
                    "default": "",
                    "description": "Optional subtype filter (e.g. 'Basic', 'Supporter', 'Item', 'Tool', 'Stadium', 'Basic Energy').",
                },
                "search": {
                    "type": "string",
                    "default": "",
                    "description": "Optional substring filter matching card name, ID, type, ability, or effect.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "ptcg_submit_deck",
        "description": (
            "Submit a custom Standard 60-card decklist to start the match. "
            "Rules: exact 60 cards from the playable pool, >=1 Basic Pokemon, <=4 copies per card name "
            "(Basic Energy unlimited), <=1 Radiant Pokemon total, <=1 ACE SPEC card total. "
            "Accepts multi-line decklist text (e.g. '4 Charmander PAF 007\\n...' or '4 PAF-007\\n...'), "
            "a list of {card_id, count} objects, or a {card_id: count} mapping."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "deck": {
                    "description": (
                        "Decklist as multi-line text (e.g. '4 PAF-007\\n3 PAF-054\\n...'), "
                        "an array of {card_id, count} entries, or an object mapping card_id to count."
                    ),
                }
            },
            "required": ["deck"],
            "additionalProperties": False,
        },
    },
]


class ActRequest(BaseModel):
    action_id: int


class SubmitDeckRequest(BaseModel):
    deck: Any


class ForfeitRequest(BaseModel):
    reason: str = "agent_exited_early"


def jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def compute_mcp_wait_sec(match: TwoSeatMatch, side: PlayerId) -> float:
    """Choose the transparent blocking window for MCP tool calls on a seat."""
    if match.has_bot_opponent(side):
        return 0.0
    move_t = match.config.move_timeout_sec or 180.0
    if match.needs_deck_build(side):
        db_t = match.config.deck_build_timeout_sec or 300.0
        base = max(move_t, db_t)
    else:
        base = move_t
    return min(base + 15.0, 300.0)


def handle_mcp_tool_call(
    match: TwoSeatMatch,
    side: PlayerId,
    name: str,
    arguments: dict[str, Any],
    *,
    mcp_wait_sec: float | None = None,
) -> tuple[str, bool]:
    wait_sec = compute_mcp_wait_sec(match, side) if mcp_wait_sec is None else mcp_wait_sec

    if name == "ptcg_get_state":
        payload = match.get_state(side, wait_sec=wait_sec)
        return payload["rendered"], False

    if name == "ptcg_act":
        if "action_id" not in arguments:
            return "Missing required parameter: action_id", True
        payload = match.act(side, arguments["action_id"], wait_sec=wait_sec)
        return payload["rendered"], (not payload["ok"])

    if name == "ptcg_query_card":
        res = match.query_card(str(arguments.get("card_id", "")), side=side)
        return res["text"], (not res["ok"])

    if name == "ptcg_get_deck":
        res = match.get_deck(side)
        return res["text"], (not res.get("ok", True))

    if name == "ptcg_query_discard":
        res = match.query_discard(side, str(arguments.get("player", "me")))
        return res["text"], (not res["ok"])

    if name == "ptcg_get_history":
        res = match.get_history(side, int(arguments.get("last_n", 20)))
        return res["text"], False

    if name == "ptcg_list_card_pool":
        res = match.list_card_pool(
            category=str(arguments.get("category", "all")),
            subtype=str(arguments.get("subtype", "")),
            search=str(arguments.get("search", "")),
            side=side,
        )
        return res["text"], (not res["ok"])

    if name == "ptcg_submit_deck":
        if "deck" not in arguments:
            return "Missing required parameter: deck", True
        payload = match.submit_deck(side, arguments["deck"], wait_sec=wait_sec)
        return payload["rendered"], (not payload["ok"])

    return f"Unknown tool: {name}", True


def handle_mcp_jsonrpc(
    match: TwoSeatMatch,
    side: PlayerId,
    body: Any,
    *,
    server_name: str,
) -> Response:
    """Process one MCP Streamable HTTP JSON-RPC 2.0 request for `(match, side)`."""
    if not isinstance(body, dict):
        return JSONResponse(
            jsonrpc_error(None, -32600, "Invalid JSON-RPC request"), status_code=400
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
            jsonrpc_result(
                req_id,
                {
                    "protocolVersion": client_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": server_name, "version": "1.0.0"},
                },
            )
        )

    if method == "ping":
        return JSONResponse(jsonrpc_result(req_id, {}))

    if method == "tools/list":
        tools = (
            MCP_TOOLS + MCP_DECK_BUILD_TOOLS
            if match.needs_deck_build(side)
            else list(MCP_TOOLS)
        )
        return JSONResponse(jsonrpc_result(req_id, {"tools": tools}))

    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return JSONResponse(
                jsonrpc_error(req_id, -32602, "Tool arguments must be an object"),
                status_code=400,
            )
        text, is_error = handle_mcp_tool_call(match, side, tool_name, arguments)
        return JSONResponse(
            jsonrpc_result(
                req_id,
                {"content": [{"type": "text", "text": text}], "isError": is_error},
            )
        )

    return JSONResponse(
        jsonrpc_error(req_id, -32601, f"Method not found: {method}"), status_code=404
    )


def register_seat_rest_routes(
    app: FastAPI,
    *,
    prefix: str,
    resolve_target: Callable[[Request], tuple[TwoSeatMatch, PlayerId]],
) -> None:
    """Register the identical set of seat-facing REST endpoints on `app`.

    All handlers are synchronous `def` functions so FastAPI executes them in its
    threadpool, ensuring `Condition.wait()` long-polling never blocks the event loop.
    """
    base = prefix.rstrip("/")

    @app.get(f"{base}/api/state")
    def api_state(
        request: Request,
        wait: float = Query(default=25.0, ge=0.0, le=300.0),
    ) -> JSONResponse:
        match, side = resolve_target(request)
        effective_wait = 0.0 if match.has_bot_opponent(side) else wait
        payload = match.get_state(side, wait_sec=effective_wait)
        status_code = 202 if payload.get("status") == "waiting" else 200
        return JSONResponse(payload, status_code=status_code)

    @app.post(f"{base}/api/act")
    def api_act(
        request: Request,
        req: ActRequest,
        wait: float = Query(default=25.0, ge=0.0, le=300.0),
    ) -> JSONResponse:
        match, side = resolve_target(request)
        effective_wait = 0.0 if match.has_bot_opponent(side) else wait
        payload = match.act(side, req.action_id, wait_sec=effective_wait)
        status_code = 202 if payload.get("status") == "waiting" else 200
        return JSONResponse(payload, status_code=status_code)

    @app.get(f"{base}/api/pool")
    def api_pool(
        request: Request,
        category: str = Query(default="all"),
        subtype: str = Query(default=""),
        search: str = Query(default=""),
    ) -> dict[str, Any]:
        match, side = resolve_target(request)
        return match.list_card_pool(
            category=category, subtype=subtype, search=search, side=side
        )

    @app.post(f"{base}/api/deck/submit")
    def api_submit_deck(
        request: Request,
        req: SubmitDeckRequest,
        wait: float = Query(default=25.0, ge=0.0, le=300.0),
    ) -> JSONResponse:
        match, side = resolve_target(request)
        effective_wait = 0.0 if match.has_bot_opponent(side) else wait
        payload = match.submit_deck(side, req.deck, wait_sec=effective_wait)
        status_code = 202 if payload.get("status") == "waiting" else 200
        return JSONResponse(payload, status_code=status_code)

    @app.get(f"{base}/api/card/{{card_id:path}}")
    def api_card(request: Request, card_id: str) -> dict[str, Any]:
        match, side = resolve_target(request)
        return match.query_card(card_id, side=side)

    @app.get(f"{base}/api/deck")
    def api_deck(request: Request) -> dict[str, Any]:
        match, side = resolve_target(request)
        return match.get_deck(side)

    @app.get(f"{base}/api/discard/{{player}}")
    def api_discard(request: Request, player: str) -> dict[str, Any]:
        match, side = resolve_target(request)
        return match.query_discard(side, player)

    @app.get(f"{base}/api/history")
    def api_history(
        request: Request,
        last_n: int = Query(default=20, ge=1, le=200),
    ) -> dict[str, Any]:
        match, side = resolve_target(request)
        return match.get_history(side, last_n)

    @app.get(f"{base}/api/status")
    def api_status(request: Request) -> dict[str, Any]:
        match, side = resolve_target(request)
        return match.get_status(side)

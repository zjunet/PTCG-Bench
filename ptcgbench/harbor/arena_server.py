"""Host-side multi-match Arena Referee Server for Two-Seat Harbor Battles.

Hosts concurrent TwoSeatMatch instances over REST (for lightweight `ptcg` CLI)
and MCP Streamable HTTP (for MCP-capable Harbor agents), with strict per-seat
token authentication, transparent long-polling, verifier outcome endpoints,
and admin lifecycle endpoints (create match / forfeit crashed agent).
"""

from __future__ import annotations

import secrets
import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from ptcg.core.enums import PlayerId

from ptcgbench.harbor.arena_session import ArenaMatchConfig, TwoSeatMatch, parse_player_side
from ptcgbench.harbor.referee_server import (
    MCP_PROTOCOL_VERSION,
    MCP_TOOLS,
    _jsonrpc_error,
    _jsonrpc_result,
)


class CreateMatchRequest(BaseModel):
    match_id: str | None = None
    deck1: str = "charizard_ex"
    deck2: str = "charizard_ex"
    seed: int = 1
    p1_label: str = "player1"
    p2_label: str = "player2"
    max_steps: int = 500
    auto_single_action: bool = True
    max_illegal_actions: int = 100
    move_timeout_sec: float = 180.0
    player_clock_sec: float = 900.0
    connect_timeout_sec: float = 180.0
    outcome_path: str | None = None
    action_log_path: str | None = None
    card_cache_path: str | None = None


class ActRequest(BaseModel):
    action_id: int


class ForfeitRequest(BaseModel):
    reason: str = "agent_exited_early"


def _extract_bearer(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    parts = authorization.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return authorization.strip()


def _handle_arena_mcp_tool(
    match: TwoSeatMatch,
    side: PlayerId,
    name: str,
    arguments: dict[str, Any],
    *,
    mcp_wait_sec: float,
) -> tuple[str, bool]:
    if name == "ptcg_get_state":
        payload = match.get_state(side, wait_sec=mcp_wait_sec)
        return payload["rendered"], False

    if name == "ptcg_act":
        if "action_id" not in arguments:
            return "Missing required parameter: action_id", True
        payload = match.act(side, arguments["action_id"], wait_sec=mcp_wait_sec)
        return payload["rendered"], (not payload["ok"])

    if name == "ptcg_query_card":
        res = match.query_card(str(arguments.get("card_id", "")))
        return res["text"], (not res["ok"])

    if name == "ptcg_get_deck":
        res = match.get_deck(side)
        return res["text"], False

    if name == "ptcg_query_discard":
        res = match.query_discard(side, str(arguments.get("player", "me")))
        return res["text"], (not res["ok"])

    if name == "ptcg_get_history":
        res = match.get_history(side, int(arguments.get("last_n", 20)))
        return res["text"], False

    return f"Unknown tool: {name}", True


def create_arena_app(admin_token: str | None = None) -> FastAPI:
    """Create the multi-match FastAPI Arena Referee app."""
    secret_admin = admin_token or secrets.token_urlsafe(24)
    matches: dict[str, TwoSeatMatch] = {}
    matches_lock = threading.Lock()

    app = FastAPI(title="PTCG Harbor Two-Seat Arena Referee", version="1.0.0")
    app.state.admin_token = secret_admin
    app.state.matches = matches

    def _require_admin(authorization: str | None) -> None:
        token = _extract_bearer(authorization)
        if not secrets.compare_digest(token, secret_admin):
            raise HTTPException(status_code=403, detail="Invalid admin token")

    def _get_match(match_id: str) -> TwoSeatMatch:
        with matches_lock:
            match = matches.get(match_id)
        if match is None:
            raise HTTPException(status_code=404, detail=f"Match {match_id!r} not found")
        return match

    def _get_seat(match: TwoSeatMatch, authorization: str | None) -> PlayerId:
        token = _extract_bearer(authorization)
        side = match.resolve_seat(token)
        if side is None:
            raise HTTPException(status_code=403, detail="Invalid seat token")
        return side

    # ------------------------------------------------------------------
    # Global health
    # ------------------------------------------------------------------

    @app.get("/health")
    def global_health() -> dict[str, Any]:
        with matches_lock:
            count = len(matches)
        return {"status": "ok", "active_matches": count}

    # ------------------------------------------------------------------
    # Admin lifecycle endpoints (host controller only)
    # ------------------------------------------------------------------

    @app.post("/admin/matches")
    def admin_create_match(
        req: CreateMatchRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_admin(authorization)
        match_id = req.match_id or f"match_{secrets.token_hex(4)}"
        cfg = ArenaMatchConfig(
            match_id=match_id,
            deck1=req.deck1,
            deck2=req.deck2,
            seed=req.seed,
            p1_label=req.p1_label,
            p2_label=req.p2_label,
            max_steps=req.max_steps,
            auto_single_action=req.auto_single_action,
            max_illegal_actions=req.max_illegal_actions,
            move_timeout_sec=req.move_timeout_sec,
            player_clock_sec=req.player_clock_sec,
            connect_timeout_sec=req.connect_timeout_sec,
            outcome_path=Path(req.outcome_path) if req.outcome_path else None,
            action_log_path=Path(req.action_log_path) if req.action_log_path else None,
            card_cache_path=Path(req.card_cache_path) if req.card_cache_path else None,
        )
        match = TwoSeatMatch(cfg)
        with matches_lock:
            matches[match_id] = match
        return {
            "match_id": match_id,
            "p1_token": match.seat_tokens[PlayerId.PLAYER1],
            "p2_token": match.seat_tokens[PlayerId.PLAYER2],
            "verifier_token": match.verifier_token,
        }

    @app.post("/admin/matches/{match_id}/forfeit/{side}")
    def admin_forfeit(
        match_id: str,
        side: str,
        req: ForfeitRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_admin(authorization)
        match = _get_match(match_id)
        losing_side = parse_player_side(side)
        return match.forfeit(losing_side, reason=req.reason)

    @app.get("/admin/matches/{match_id}/summary")
    def admin_summary(
        match_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_admin(authorization)
        match = _get_match(match_id)
        return match.get_outcome(None)

    # ------------------------------------------------------------------
    # Per-match health & verifier outcome endpoints
    # ------------------------------------------------------------------

    @app.get("/matches/{match_id}/health")
    def match_health(match_id: str) -> dict[str, Any]:
        match = _get_match(match_id)
        summary = match.get_outcome(None)
        return {
            "status": "ok",
            "match_id": match_id,
            "game_over": summary["finished"],
            "turn_number": summary["turn_number"],
        }

    @app.get("/matches/{match_id}/outcome")
    def match_outcome(
        match_id: str,
        side: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        match = _get_match(match_id)
        token = _extract_bearer(authorization)
        if not (
            match.is_valid_verifier(token) or secrets.compare_digest(token, secret_admin)
        ):
            raise HTTPException(status_code=403, detail="Invalid verifier token")
        perspective = parse_player_side(side) if side else None
        return match.get_outcome(perspective)

    # ------------------------------------------------------------------
    # Per-match REST API (matches `ptcg` CLI paths under /matches/{id})
    # Note: sync `def` handlers run in FastAPI's threadpool so Condition.wait
    # never blocks the asyncio event loop for other matches/seats.
    # ------------------------------------------------------------------

    @app.get("/matches/{match_id}/api/state")
    def api_state(
        match_id: str,
        wait: float = Query(default=25.0, ge=0.0, le=300.0),
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        match = _get_match(match_id)
        side = _get_seat(match, authorization)
        payload = match.get_state(side, wait_sec=wait)
        status_code = 202 if payload.get("status") == "waiting" else 200
        return JSONResponse(payload, status_code=status_code)

    @app.post("/matches/{match_id}/api/act")
    def api_act(
        match_id: str,
        req: ActRequest,
        wait: float = Query(default=25.0, ge=0.0, le=300.0),
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        match = _get_match(match_id)
        side = _get_seat(match, authorization)
        payload = match.act(side, req.action_id, wait_sec=wait)
        status_code = 202 if payload.get("status") == "waiting" else 200
        return JSONResponse(payload, status_code=status_code)

    @app.get("/matches/{match_id}/api/card/{card_id:path}")
    def api_card(
        match_id: str,
        card_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        match = _get_match(match_id)
        _get_seat(match, authorization)
        return match.query_card(card_id)

    @app.get("/matches/{match_id}/api/deck")
    def api_deck(
        match_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        match = _get_match(match_id)
        side = _get_seat(match, authorization)
        return match.get_deck(side)

    @app.get("/matches/{match_id}/api/discard/{player}")
    def api_discard(
        match_id: str,
        player: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        match = _get_match(match_id)
        side = _get_seat(match, authorization)
        return match.query_discard(side, player)

    @app.get("/matches/{match_id}/api/history")
    def api_history(
        match_id: str,
        last_n: int = Query(default=20, ge=1, le=200),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        match = _get_match(match_id)
        side = _get_seat(match, authorization)
        return match.get_history(side, last_n)

    @app.get("/matches/{match_id}/api/status")
    def api_status(
        match_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        match = _get_match(match_id)
        side = _get_seat(match, authorization)
        return match.get_status(side)

    # ------------------------------------------------------------------
    # Per-seat MCP Streamable HTTP endpoint (token embedded in URL path)
    # ------------------------------------------------------------------

    @app.post("/matches/{match_id}/mcp/{seat_token}")
    def mcp_endpoint(
        match_id: str,
        seat_token: str,
        body: dict[str, Any],
    ) -> Response:
        match = _get_match(match_id)
        side = match.resolve_seat(seat_token)
        if side is None:
            return JSONResponse(_jsonrpc_error(None, -32001, "Invalid seat token"), status_code=403)

        req_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params") or {}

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
                        "serverInfo": {"name": "ptcg-harbor-arena", "version": "1.0.0"},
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
            # For MCP clients, block for the full opponent move window transparently.
            mcp_wait = min(match.config.move_timeout_sec + 15.0, 300.0)
            text, is_error = _handle_arena_mcp_tool(
                match, side, tool_name, arguments, mcp_wait_sec=mcp_wait
            )
            return JSONResponse(
                _jsonrpc_result(
                    req_id,
                    {"content": [{"type": "text", "text": text}], "isError": is_error},
                )
            )

        return JSONResponse(
            _jsonrpc_error(req_id, -32601, f"Method not found: {method}"), status_code=404
        )

    @app.delete("/matches/{match_id}/mcp/{seat_token}")
    def mcp_delete(match_id: str, seat_token: str) -> Response:
        return Response(status_code=200)

    return app

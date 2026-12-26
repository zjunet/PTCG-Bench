"""Host-side multi-match Arena Referee Server for Two-Seat Harbor Battles.

Hosts concurrent `TwoSeatMatch` instances over the exact same unified REST and
MCP Streamable HTTP protocol (`ptcgbench.harbor.protocol`) as Single-Agent Mode,
adding per-seat Bearer/path token isolation, verifier outcome endpoints, and
admin match lifecycle endpoints.
"""

from __future__ import annotations

import secrets
import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from ptcg.core.enums import PlayerId

from ptcgbench.harbor.arena_session import ArenaMatchConfig, TwoSeatMatch, parse_player_side
from ptcgbench.harbor.protocol import (
    ForfeitRequest,
    handle_mcp_jsonrpc,
    jsonrpc_error,
    register_seat_rest_routes,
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
    move_timeout_sec: float | None = 180.0
    player_clock_sec: float | None = 900.0
    connect_timeout_sec: float | None = 180.0
    deck_build_mode: bool = False
    deck_build_timeout_sec: float | None = 300.0
    max_deck_submissions: int = 20
    outcome_path: str | None = None
    action_log_path: str | None = None
    card_cache_path: str | None = None


def _extract_bearer(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    parts = authorization.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return authorization.strip()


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

    def _resolve_target(request: Request) -> tuple[TwoSeatMatch, PlayerId]:
        match_id = str(request.path_params["match_id"])
        match = _get_match(match_id)
        side = _get_seat(match, request.headers.get("authorization"))
        return match, side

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
            deck_build_mode=req.deck_build_mode,
            deck_build_timeout_sec=req.deck_build_timeout_sec,
            max_deck_submissions=req.max_deck_submissions,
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
            "phase": summary["phase"],
            "deck_build_mode": summary["deck_build_mode"],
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
    # Unified seat REST & MCP endpoints (shared with Single-Agent Mode)
    # ------------------------------------------------------------------

    register_seat_rest_routes(
        app,
        prefix="/matches/{match_id}",
        resolve_target=_resolve_target,
    )

    @app.post("/matches/{match_id}/mcp/{seat_token}")
    async def mcp_endpoint(
        match_id: str,
        seat_token: str,
        request: Request,
    ) -> Response:
        match = _get_match(match_id)
        side = match.resolve_seat(seat_token)
        if side is None:
            return JSONResponse(jsonrpc_error(None, -32001, "Invalid seat token"), status_code=403)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(jsonrpc_error(None, -32700, "Parse error"), status_code=400)
        return await run_in_threadpool(
            handle_mcp_jsonrpc,
            match,
            side,
            body,
            server_name="ptcg-harbor-arena",
        )

    @app.delete("/matches/{match_id}/mcp/{seat_token}")
    def mcp_delete(match_id: str, seat_token: str) -> Response:
        return Response(status_code=200)

    return app

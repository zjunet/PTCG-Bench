"""Unit tests for PTCG Harbor indexed referee session, REST API, MCP endpoint, and Oracle."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from ptcgbench.harbor.oracle_player import _score_action
from ptcgbench.harbor.referee_server import create_app
from ptcgbench.harbor.session import GameSessionConfig, PTCGIndexedSession


def _make_session(
    tmp_path: Path,
    *,
    seed: int = 1,
    agent_side: str = "player1",
    opponent: str = "random",
    max_steps: int = 500,
) -> PTCGIndexedSession:
    cfg = GameSessionConfig(
        deck1="charizard_ex",
        deck2="charizard_ex",
        seed=seed,
        agent_side=agent_side,
        opponent=opponent,
        max_steps=max_steps,
        outcome_path=tmp_path / "outcome.json",
        action_log_path=tmp_path / "action_log.jsonl",
    )
    return PTCGIndexedSession(cfg)


def test_session_hides_opponent_hand_and_handles_both_sides(tmp_path: Path) -> None:
    for side in ("player1", "player2"):
        session = _make_session(tmp_path / side, seed=2, agent_side=side)
        state = session.get_state()
        assert state["ok"] is True
        assert state["agent_side"] == side
        assert "hand" in state["state"]["my"]
        assert "hand" not in state["state"]["opponent"]
        assert state["state"]["opponent"]["hand_count"] >= 0
        assert len(state["available_actions"]) >= 2 or state["game_over"]
        assert "Available Actions" in state["rendered"] or "GAME OVER" in state["rendered"]


def test_session_rejects_illegal_action_without_advancing(tmp_path: Path) -> None:
    session = _make_session(tmp_path, seed=1)
    before = session.get_state()
    steps_before = before["total_steps"]

    bad = session.act(9999)
    assert bad["ok"] is False
    assert "Invalid action_id" in bad["message"]
    assert bad["total_steps"] == steps_before
    assert session.get_status()["illegal_actions"] == 1


def test_session_completes_full_game_and_persists_outcome(tmp_path: Path) -> None:
    session = _make_session(tmp_path, seed=3, agent_side="player1", opponent="random")
    state = session.get_state()
    guard = 0
    while not state["game_over"] and guard < 400:
        actions = state["available_actions"]
        best = max(actions, key=lambda a: (_score_action(a["description"], state), -a["id"]))
        state = session.act(best["id"])
        assert state["ok"] is True
        guard += 1

    assert state["game_over"] is True
    assert "=== GAME OVER ===" in state["rendered"]
    outcome = state["outcome"]
    assert outcome["finished"] is True
    assert outcome["result"] in {"win", "loss", "draw"}

    # Outcome file persisted on disk
    disk_outcome = json.loads((tmp_path / "outcome.json").read_text(encoding="utf-8"))
    assert disk_outcome["finished"] is True
    assert disk_outcome["result"] == outcome["result"]
    assert (tmp_path / "action_log.jsonl").exists()

    # Further actions after game over are rejected cleanly
    after = session.act(0)
    assert after["ok"] is False
    assert "already over" in after["message"].lower()


def test_rest_and_mcp_endpoints(tmp_path: Path) -> None:
    session = _make_session(tmp_path, seed=2)
    app = create_app(session)
    client = TestClient(app)

    # REST health & state
    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"

    r_state = client.get("/api/state")
    assert r_state.status_code == 200
    st = r_state.json()
    assert st["ok"] is True
    assert len(st["available_actions"]) >= 1

    # REST card & discard & history
    first_card_id = st["state"]["my"]["hand"][0]["id"]
    r_card = client.get(f"/api/card/{first_card_id}")
    assert r_card.status_code == 200
    assert r_card.json()["ok"] is True

    r_discard = client.get("/api/discard/me")
    assert r_discard.status_code == 200
    assert r_discard.json()["ok"] is True

    # MCP JSON-RPC 2.0 flow
    r_init = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}},
        },
    )
    assert r_init.status_code == 200
    assert r_init.json()["result"]["serverInfo"]["name"] == "ptcg-harbor-referee"

    r_notif = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r_notif.status_code == 202

    r_tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert r_tools.status_code == 200
    tool_names = [t["name"] for t in r_tools.json()["result"]["tools"]]
    assert tool_names == [
        "ptcg_get_state",
        "ptcg_act",
        "ptcg_query_card",
        "ptcg_get_deck",
        "ptcg_query_discard",
        "ptcg_get_history",
    ]

    r_deck = client.get("/api/deck")
    assert r_deck.status_code == 200
    assert r_deck.json()["total_cards"] == 60
    assert "PAF-054" in r_deck.json()["text"]

    r_mcp_deck = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {"name": "ptcg_get_deck", "arguments": {}},
        },
    )
    assert r_mcp_deck.status_code == 200
    assert "Charizard ex (PAF-054)" in r_mcp_deck.json()["result"]["content"][0]["text"]

    r_call_state = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "ptcg_get_state", "arguments": {}},
        },
    )
    assert r_call_state.status_code == 200
    assert r_call_state.json()["result"]["isError"] is False
    assert "Turn " in r_call_state.json()["result"]["content"][0]["text"]

    r_call_act = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "ptcg_act", "arguments": {"action_id": 0}},
        },
    )
    assert r_call_act.status_code == 200
    assert r_call_act.json()["result"]["isError"] is False
    assert "Executed:" in r_call_act.json()["result"]["content"][0]["text"]

    r_call_card = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "ptcg_query_card", "arguments": {"card_id": first_card_id}},
        },
    )
    assert r_call_card.status_code == 200
    assert r_call_card.json()["result"]["isError"] is False

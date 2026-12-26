"""Unit tests for Two-Seat PTCG Harbor Arena session, REST/MCP server, auth, and forfeit."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from ptcg.core.enums import PlayerId

from ptcgbench.harbor.arena import PlayerSpec, build_match_plans
from ptcgbench.harbor.arena_server import create_arena_app
from ptcgbench.harbor.arena_session import ArenaMatchConfig, TwoSeatMatch
from ptcgbench.harbor.oracle_player import _score_action


def test_two_seat_concurrent_full_game_and_hand_isolation(tmp_path: Path) -> None:
    cfg = ArenaMatchConfig(
        match_id="test_m1",
        deck1="charizard_ex",
        deck2="charizard_ex",
        seed=5,
        p1_label="bot_a",
        p2_label="bot_b",
        outcome_path=tmp_path / "outcome.json",
        action_log_path=tmp_path / "action_log.jsonl",
    )
    match = TwoSeatMatch(cfg)
    finals: dict[PlayerId, dict] = {}
    errors: list[BaseException] = []

    def _play(side: PlayerId) -> None:
        try:
            st = match.get_state(side, wait_sec=5.0)
            while st.get("status") == "waiting":
                st = match.get_state(side, wait_sec=5.0)
            while not st.get("game_over"):
                assert "hand" in st["state"]["my"]
                assert "hand" not in st["state"]["opponent"]
                actions = st["available_actions"]
                best = max(actions, key=lambda a: (_score_action(a["description"], st), -a["id"]))
                st = match.act(side, best["id"], wait_sec=5.0)
                while st.get("status") == "waiting":
                    st = match.get_state(side, wait_sec=5.0)
            finals[side] = st
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=_play, args=(PlayerId.PLAYER1,))
    t2 = threading.Thread(target=_play, args=(PlayerId.PLAYER2,))
    t1.start()
    t2.start()
    t1.join(timeout=30.0)
    t2.join(timeout=30.0)

    assert not errors, f"Unexpected errors: {errors}"
    assert not t1.is_alive() and not t2.is_alive()
    assert finals[PlayerId.PLAYER1]["game_over"] is True
    assert finals[PlayerId.PLAYER2]["game_over"] is True

    o1 = finals[PlayerId.PLAYER1]["outcome"]
    o2 = finals[PlayerId.PLAYER2]["outcome"]
    assert o1["finished"] is True and o2["finished"] is True
    assert o1["win"] + o2["win"] == 1.0
    assert (tmp_path / "outcome.json").exists()
    assert (tmp_path / "action_log.jsonl").exists()
    disk = json.loads((tmp_path / "outcome.json").read_text(encoding="utf-8"))
    assert disk["finished"] is True


def test_forfeit_wakes_blocked_opponent_promptly(tmp_path: Path) -> None:
    match = TwoSeatMatch(
        ArenaMatchConfig(
            match_id="test_forfeit",
            seed=1,
            outcome_path=tmp_path / "outcome.json",
        )
    )
    # Determine which side is NOT currently active so it blocks in get_state
    p1_check = match.get_state(PlayerId.PLAYER1, wait_sec=0.01)
    waiting_side = (
        PlayerId.PLAYER2 if p1_check.get("status") != "waiting" else PlayerId.PLAYER1
    )
    active_side = PlayerId.PLAYER1 if waiting_side == PlayerId.PLAYER2 else PlayerId.PLAYER2

    woke_payload: dict = {}
    started = time.monotonic()

    def _waiter() -> None:
        woke_payload.update(match.get_state(waiting_side, wait_sec=15.0))

    th = threading.Thread(target=_waiter)
    th.start()
    time.sleep(0.15)
    match.forfeit(active_side, reason="simulated_crash")
    th.join(timeout=3.0)
    elapsed = time.monotonic() - started

    assert not th.is_alive()
    assert elapsed < 3.0
    assert woke_payload["game_over"] is True
    assert woke_payload["outcome"]["result"] == "win"
    assert woke_payload["outcome"]["win"] == 1.0
    assert woke_payload["outcome"]["termination_reason"] == "simulated_crash"


def test_arena_server_auth_202_waiting_and_mcp(tmp_path: Path) -> None:
    app = create_arena_app(admin_token="secret-admin")
    client = TestClient(app)

    # Admin auth required
    assert client.post("/admin/matches", json={"match_id": "m1"}).status_code == 401
    assert (
        client.post(
            "/admin/matches",
            json={"match_id": "m1"},
            headers={"Authorization": "Bearer wrong"},
        ).status_code
        == 403
    )

    r_create = client.post(
        "/admin/matches",
        json={"match_id": "m1", "seed": 1, "p1_label": "A", "p2_label": "B"},
        headers={"Authorization": "Bearer secret-admin"},
    )
    assert r_create.status_code == 200
    creds = r_create.json()
    p1_tok = creds["p1_token"]
    p2_tok = creds["p2_token"]
    ver_tok = creds["verifier_token"]

    # Seat token rejected on /outcome
    assert (
        client.get(
            "/matches/m1/outcome?side=player1",
            headers={"Authorization": f"Bearer {p1_tok}"},
        ).status_code
        == 403
    )

    # Verifier token allowed on /outcome
    r_out = client.get(
        "/matches/m1/outcome?side=player1",
        headers={"Authorization": f"Bearer {ver_tok}"},
    )
    assert r_out.status_code == 200
    assert r_out.json()["agent_side"] == "player1"

    # P1 active -> 200; P2 non-active with tiny wait -> 202 waiting
    r_p1 = client.get(
        "/matches/m1/api/state?wait=0.05",
        headers={"Authorization": f"Bearer {p1_tok}"},
    )
    r_p2 = client.get(
        "/matches/m1/api/state?wait=0.05",
        headers={"Authorization": f"Bearer {p2_tok}"},
    )
    assert {r_p1.status_code, r_p2.status_code} == {200, 202}

    # MCP per-seat endpoint
    r_mcp_bad = client.post(
        "/matches/m1/mcp/invalid-token",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert r_mcp_bad.status_code == 403

    r_mcp_tools = client.post(
        f"/matches/m1/mcp/{p1_tok}",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert r_mcp_tools.status_code == 200
    assert len(r_mcp_tools.json()["result"]["tools"]) == 6

    r_deck = client.get(
        "/matches/m1/api/deck",
        headers={"Authorization": f"Bearer {p1_tok}"},
    )
    assert r_deck.status_code == 200
    assert r_deck.json()["total_cards"] == 60


def test_flexible_card_lookup_and_formatting_fixes(tmp_path: Path) -> None:
    session = TwoSeatMatch(ArenaMatchConfig(match_id="fmt_test", seed=5))

    # Lookup by card name (exact), unpadded ID, and exact ID
    by_name = session.query_card("Charizard ex")
    assert by_name["ok"] is True
    assert by_name["card_id"] == "PAF-054"
    assert "Weakness: None" in by_name["text"]
    assert "Retreat Cost: 2" in by_name["text"]

    by_unpadded = session.query_card("OBF-80")
    assert by_unpadded["ok"] is True
    assert by_unpadded["card_id"] == "OBF-080"
    assert "Free (0 Energy)" in by_unpadded["text"]
    assert "Retreat Cost: 0" in by_unpadded["text"]

    by_name_cleffa = session.query_card("Cleffa")
    assert by_name_cleffa["ok"] is True
    assert by_name_cleffa["card_id"] == "OBF-080"

    fire_energy = session.query_card("SVE-002")
    assert fire_energy["ok"] is True
    assert "Type: Basic Energy" in fire_energy["text"]
    assert "Special Energy" not in fire_energy["text"]

    # Setup phase hides misleading Turn flags: supporter_used and includes card IDs in choices
    st = session.get_state(PlayerId.PLAYER1, wait_sec=0.05)
    if st.get("status") == "waiting":
        st = session.get_state(PlayerId.PLAYER2, wait_sec=0.05)
    rendered = st["rendered"]
    assert "(SETUP)" in rendered
    assert "supporter_used" not in rendered
    assert "left (0 taken)" in rendered
    assert any("(" in a["description"] and "-" in a["description"] for a in st["available_actions"])


def test_player_spec_and_symmetric_match_plans() -> None:
    p1 = PlayerSpec.parse("chat=terminus-2:deepseek/deepseek-chat")
    p2 = PlayerSpec.parse("terminus-2:deepseek/deepseek-reasoner")
    p3 = PlayerSpec.parse("oracle")
    assert p1 == PlayerSpec("chat", "terminus-2", "deepseek/deepseek-chat")
    assert p2 == PlayerSpec(
        "terminus-2:deepseek/deepseek-reasoner", "terminus-2", "deepseek/deepseek-reasoner"
    )
    assert p3 == PlayerSpec("oracle", "oracle", None)

    plans = build_match_plans(
        players=[p1, p2],
        seeds=[1, 2],
        deck1="charizard_ex",
        deck2="charizard_ex",
        symmetric=True,
    )
    assert len(plans) == 4
    assert plans[0].p1 == p1 and plans[0].p2 == p2 and plans[0].seed == 1
    assert plans[1].p1 == p2 and plans[1].p2 == p1 and plans[1].seed == 1

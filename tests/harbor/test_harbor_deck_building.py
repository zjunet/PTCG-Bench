"""Unit & integration tests for Standard 60-card Deck-Building in Harbor Single-Agent & Arena Modes."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from ptcg.core.card_registry import registry
from ptcg.core.enums import PlayerId
from ptcg.utils.load_deck import DECKS_DIR

from ptcgbench.agents.tools.card_query import CardQueryTool
from ptcgbench.harbor.arena import (
    PlayerSpec,
    _render_arena_instruction,
    build_match_plans,
    classify_match_validity,
)
from ptcgbench.harbor.arena_server import create_arena_app
from ptcgbench.harbor.arena_session import ArenaMatchConfig, TwoSeatMatch
from ptcgbench.harbor.deck_builder import get_card_pool, validate_standard_deck
from ptcgbench.harbor.oracle_player import _ORACLE_CUSTOM_DECK, _score_action
from ptcgbench.harbor.referee_server import create_app
from ptcgbench.harbor.replay_verifier import verify_arena_match, verify_single_agent_match
from ptcgbench.harbor.session import GameSessionConfig, PTCGIndexedSession


def _builtin_deck_text(name: str) -> str:
    return (DECKS_DIR / f"{name}.txt").read_text(encoding="utf-8")


# ----------------------------------------------------------------------
# 1. Card pool & Standard 60-card deck validation tests
# ----------------------------------------------------------------------


def test_card_pool_covers_all_registry_cards_and_filters() -> None:
    cq = CardQueryTool()
    pool = get_card_pool(cq)
    assert pool["ok"] is True
    assert pool["total_pool_cards"] == len(registry.list_all())
    assert pool["count"] == len(registry.list_all())

    # Every engine-registered card is also present in card_data_cache.json
    for cid in registry.list_all():
        assert cq.query(cid) is not None, f"Missing cache entry for {cid}"

    # Category & subtype & search filters
    pokes = get_card_pool(cq, category="pokemon", subtype="Basic")
    assert pokes["ok"] is True and pokes["count"] > 0
    assert all(c["category"] == "pokemon" and c["subtype"] == "Basic" for c in pokes["cards"])

    ace = get_card_pool(cq, search="ACE SPEC")
    assert ace["ok"] is True
    ace_ids = {c["id"] for c in ace["cards"]}
    assert ace_ids == {"TEF-153", "TEF-157", "TWM-152", "TWM-163"}

    radiant = get_card_pool(cq, search="Radiant")
    assert {c["id"] for c in radiant["cards"]} == {"ASR-046", "CRZ-020"}


def test_standard_60_card_validator_rules_and_formats() -> None:
    cq = CardQueryTool()

    # All built-in engine decks + Oracle deck are valid Standard 60-card decks
    for p in sorted(DECKS_DIR.glob("*.txt")):
        res = validate_standard_deck(p.read_text(encoding="utf-8"), cq, deck_name=p.stem)
        assert res.ok is True, f"{p.name} failed: {res.errors}"
        assert res.total_cards == 60

    res_oracle = validate_standard_deck(_ORACLE_CUSTOM_DECK, cq)
    assert res_oracle.ok is True
    assert res_oracle.summary["total_cards"] == 60

    # Flexible formats: compact text, JSON list, JSON dict, JSON string
    minimal_dict = {"PAF-007": 4, "SVE-002": 56}
    assert validate_standard_deck(minimal_dict, cq).ok is True
    assert validate_standard_deck(json.dumps(minimal_dict), cq).ok is True
    assert validate_standard_deck(
        [{"card_id": "PAF-007", "count": 4}, {"id": "SVE-002", "count": 56}], cq
    ).ok is True
    assert validate_standard_deck("4x PAF-007\n56 SVE-002", cq).ok is True

    # Reject != 60 cards
    r_59 = validate_standard_deck({"PAF-007": 3, "SVE-002": 56}, cq)
    assert r_59.ok is False
    assert any("exactly 60" in e for e in r_59.errors)

    # Reject 0 Basic Pokemon
    r_no_basic = validate_standard_deck({"SVE-002": 60}, cq)
    assert r_no_basic.ok is False
    assert any("Basic" in e for e in r_no_basic.errors)

    # Reject >4 copies combined across different prints with the same card name (Charmander)
    r_same_name = validate_standard_deck({"PAF-007": 3, "OBF-026": 2, "SVE-002": 55}, cq)
    assert r_same_name.ok is False
    assert any("Charmander" in e and "5 total" in e for e in r_same_name.errors)

    # Reject >1 Radiant Pokemon total
    r_radiant = validate_standard_deck(
        {"CRZ-020": 1, "ASR-046": 1, "PAF-007": 4, "SVE-002": 54}, cq
    )
    assert r_radiant.ok is False
    assert any("Radiant" in e for e in r_radiant.errors)

    # Reject >1 ACE SPEC card total
    r_ace = validate_standard_deck(
        {"TEF-157": 1, "TWM-163": 1, "PAF-007": 4, "SVE-002": 54}, cq
    )
    assert r_ace.ok is False
    assert any("ACE SPEC" in e for e in r_ace.errors)

    # Reject unknown card ID
    r_unknown = validate_standard_deck({"ZZZ-999": 4, "PAF-007": 4, "SVE-002": 52}, cq)
    assert r_unknown.ok is False
    assert any("ZZZ-999" in e for e in r_unknown.errors)


# ----------------------------------------------------------------------
# 2. Single-Agent Mode: deck-building -> battle -> replay verification
# ----------------------------------------------------------------------


def test_single_agent_deck_build_rest_mcp_and_full_game(tmp_path: Path) -> None:
    cfg = GameSessionConfig(
        deck1="custom",
        deck2="charizard_ex",
        seed=3,
        agent_side="player1",
        opponent="random",
        deck_build_mode=True,
        outcome_path=tmp_path / "outcome.json",
        action_log_path=tmp_path / "action_log.jsonl",
    )
    session = PTCGIndexedSession(cfg)
    app = create_app(session)
    client = TestClient(app)

    # Starts in deck_building phase
    st = client.get("/api/state").json()
    assert st["ok"] is True
    assert st["phase"] == "deck_building"
    assert st["deck_submitted"] is False
    assert "DECK BUILDING PHASE" in st["rendered"]

    # Gameplay act rejected before deck submission
    bad_act = client.post("/api/act", json={"action_id": 0}).json()
    assert bad_act["ok"] is False
    assert "deck_building" in bad_act["message"]

    # Discard and deck endpoints behave cleanly before match starts
    assert client.get("/api/deck").json()["ok"] is False
    assert client.get("/api/discard/me").json()["ok"] is True

    # MCP tools/list exposes all 8 tools in deck_build_mode
    r_tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tool_names = [t["name"] for t in r_tools.json()["result"]["tools"]]
    assert "ptcg_list_card_pool" in tool_names
    assert "ptcg_submit_deck" in tool_names
    assert len(tool_names) == 8

    # MCP list card pool works
    r_pool = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "ptcg_list_card_pool", "arguments": {"category": "energy"}},
        },
    )
    assert r_pool.json()["result"]["isError"] is False
    assert "SVE-002" in r_pool.json()["result"]["content"][0]["text"]

    # Invalid deck submission rejected with detailed errors
    bad_deck = client.post("/api/deck/submit", json={"deck": {"PAF-007": 4, "SVE-002": 10}}).json()
    assert bad_deck["ok"] is False
    assert bad_deck["phase"] == "deck_building"
    assert bad_deck["invalid_deck_submissions"] == 1

    # Valid deck submission via REST transitions directly into playing phase!
    started = client.post("/api/deck/submit", json={"deck": _ORACLE_CUSTOM_DECK}).json()
    assert started["ok"] is True
    assert started["phase"] == "playing"
    assert started["deck_submitted"] is True
    assert started["state"] is not None
    assert (tmp_path / "agent_deck.txt").exists()

    # Locked deck visible via /api/deck
    deck_resp = client.get("/api/deck").json()
    assert deck_resp["ok"] is True
    assert deck_resp["total_cards"] == 60

    # Play full game to completion
    state = started
    guard = 0
    while not state["game_over"] and guard < 400:
        actions = state["available_actions"]
        best = max(actions, key=lambda a: (_score_action(a["description"], state), -a["id"]))
        state = client.post("/api/act", json={"action_id": best["id"]}).json()
        assert state["ok"] is True
        guard += 1

    assert state["game_over"] is True
    disk_outcome = json.loads((tmp_path / "outcome.json").read_text(encoding="utf-8"))
    assert disk_outcome["finished"] is True
    assert disk_outcome["deck_build_mode"] is True
    assert disk_outcome["deck_submitted"] is True
    assert disk_outcome["invalid_deck_submissions"] == 1
    assert len(disk_outcome["agent_deck_lines"]) > 0

    # Deterministic replay verifier reproduces the deck-building match cleanly
    vr = verify_single_agent_match(
        disk_outcome,
        tmp_path / "action_log.jsonl",
        match_id="db_single",
        require_hash_seed_zero=False,
    )
    assert vr.passed is True, f"Replay errors: {vr.errors}"


def test_single_agent_max_invalid_deck_submissions_ends_game(tmp_path: Path) -> None:
    session = PTCGIndexedSession(
        GameSessionConfig(
            deck1="custom",
            deck2="charizard_ex",
            seed=1,
            deck_build_mode=True,
            max_deck_submissions=2,
            outcome_path=tmp_path / "outcome.json",
        )
    )
    r1 = session.submit_deck({"SVE-002": 10})
    assert r1["ok"] is False and r1["game_over"] is False
    r2 = session.submit_deck({"SVE-002": 10})
    assert r2["ok"] is False and r2["game_over"] is True
    assert r2["outcome"]["result"] == "loss"
    assert r2["outcome"]["termination_reason"] == "max_invalid_deck_submissions"


# ----------------------------------------------------------------------
# 3. Two-Seat Arena Mode: blind deck-building barrier -> concurrent battle
# ----------------------------------------------------------------------


def test_two_seat_arena_blind_deck_build_and_full_game(tmp_path: Path) -> None:
    cfg = ArenaMatchConfig(
        match_id="arena_db_1",
        deck1="custom",
        deck2="custom",
        seed=5,
        p1_label="builder_a",
        p2_label="builder_b",
        deck_build_mode=True,
        outcome_path=tmp_path / "outcome.json",
        action_log_path=tmp_path / "action_log.jsonl",
    )
    match = TwoSeatMatch(cfg)
    finals: dict[PlayerId, dict] = {}
    errors: list[BaseException] = []

    p1_deck = _ORACLE_CUSTOM_DECK
    p2_deck = _builtin_deck_text("gardevori_ex")

    def _run_seat(side: PlayerId, deck_text: str, delay_sec: float) -> None:
        try:
            st = match.get_state(side, wait_sec=5.0)
            assert st["phase"] == "deck_building"
            assert st["deck_submitted"] is False
            # Neither seat can see the other's deck during deck building
            assert match.get_deck(side)["ok"] is False
            if delay_sec > 0:
                time.sleep(delay_sec)
            st = match.submit_deck(side, deck_text, wait_sec=5.0)
            while st.get("status") == "waiting":
                st = match.get_state(side, wait_sec=5.0)
            assert st["phase"] == "playing"
            assert match.get_deck(side)["total_cards"] == 60
            while not st.get("game_over"):
                actions = st["available_actions"]
                best = max(actions, key=lambda a: (_score_action(a["description"], st), -a["id"]))
                st = match.act(side, best["id"], wait_sec=5.0)
                while st.get("status") == "waiting":
                    st = match.get_state(side, wait_sec=5.0)
            finals[side] = st
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    # P1 submits immediately and waits on the blind barrier; P2 submits 0.2s later
    t1 = threading.Thread(target=_run_seat, args=(PlayerId.PLAYER1, p1_deck, 0.0))
    t2 = threading.Thread(target=_run_seat, args=(PlayerId.PLAYER2, p2_deck, 0.2))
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
    assert o1["deck_submitted"] is True and o2["deck_submitted"] is True
    assert o1["win"] + o2["win"] == 1.0
    assert (tmp_path / "p1_deck.txt").exists()
    assert (tmp_path / "p2_deck.txt").exists()

    summary = json.loads((tmp_path / "outcome.json").read_text(encoding="utf-8"))
    assert summary["deck_build_mode"] is True
    assert summary["phase"] == "playing"

    # Deterministic replay verifier reproduces the two-seat deck-building match cleanly
    vr = verify_arena_match(
        summary,
        tmp_path / "action_log.jsonl",
        match_id="arena_db_1",
        require_hash_seed_zero=False,
    )
    assert vr.passed is True, f"Replay errors: {vr.errors}"


def test_two_seat_arena_deck_build_timeout_wakes_opponent(tmp_path: Path) -> None:
    match = TwoSeatMatch(
        ArenaMatchConfig(
            match_id="arena_db_timeout",
            deck1="custom",
            deck2="custom",
            seed=1,
            deck_build_mode=True,
            deck_build_timeout_sec=0.3,
            outcome_path=tmp_path / "outcome.json",
        )
    )
    # Both seats connect
    assert match.get_state(PlayerId.PLAYER1, wait_sec=0.05)["phase"] == "deck_building"
    assert match.get_state(PlayerId.PLAYER2, wait_sec=0.05)["phase"] == "deck_building"

    # P1 submits valid deck and waits; P2 never submits and times out
    woke: dict = {}

    def _p1_submit() -> None:
        woke.update(match.submit_deck(PlayerId.PLAYER1, _ORACLE_CUSTOM_DECK, wait_sec=5.0))

    th = threading.Thread(target=_p1_submit)
    th.start()
    th.join(timeout=5.0)

    assert not th.is_alive()
    assert woke["game_over"] is True
    assert woke["outcome"]["result"] == "win"
    assert woke["outcome"]["termination_reason"] == "player2_deck_build_timeout"

    # Deck-build timeout is classified as a valid gameplay/deck-build outcome (not infra void)
    summary = match.get_outcome(None)
    validity, reason = classify_match_validity(summary)
    assert validity == "valid" and reason is None


def test_arena_server_asymmetric_deck_build_http_and_mcp(tmp_path: Path) -> None:
    app = create_arena_app(admin_token="secret-admin")
    client = TestClient(app)

    # P1 builds custom deck; P2 uses pre-fixed charizard_ex
    r_create = client.post(
        "/admin/matches",
        json={
            "match_id": "asym_1",
            "deck1": "custom",
            "deck2": "charizard_ex",
            "seed": 1,
            "p1_label": "Builder",
            "p2_label": "Fixed",
        },
        headers={"Authorization": "Bearer secret-admin"},
    )
    assert r_create.status_code == 200
    creds = r_create.json()
    p1_tok, p2_tok = creds["p1_token"], creds["p2_token"]

    # P1 gets 8 MCP tools; P2 (fixed deck) gets 6 MCP tools
    p1_tools = client.post(
        f"/matches/asym_1/mcp/{p1_tok}",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    ).json()["result"]["tools"]
    p2_tools = client.post(
        f"/matches/asym_1/mcp/{p2_tok}",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    ).json()["result"]["tools"]
    assert len(p1_tools) == 8
    assert len(p2_tools) == 6

    # P2 polls /api/state -> 202 waiting (deck_building) while P1 hasn't submitted
    r_p2_wait = client.get(
        "/matches/asym_1/api/state?wait=0.05",
        headers={"Authorization": f"Bearer {p2_tok}"},
    )
    assert r_p2_wait.status_code == 202
    assert r_p2_wait.json()["waiting_reason"] == "deck_building"

    # P1 browses pool and submits valid 60-card deck -> match immediately starts!
    r_pool = client.get(
        "/matches/asym_1/api/pool?category=pokemon",
        headers={"Authorization": f"Bearer {p1_tok}"},
    )
    assert r_pool.status_code == 200
    assert r_pool.json()["count"] > 0

    r_sub = client.post(
        "/matches/asym_1/api/deck/submit?wait=0.05",
        json={"deck": _ORACLE_CUSTOM_DECK},
        headers={"Authorization": f"Bearer {p1_tok}"},
    )
    assert r_sub.status_code in {200, 202}
    assert r_sub.json()["phase"] == "playing"


def test_arena_deck_build_plans_and_instructions() -> None:
    p1 = PlayerSpec.parse("a=oracle")
    p2 = PlayerSpec.parse("b=oracle")
    plans = build_match_plans(
        players=[p1, p2],
        seeds=[1],
        deck1="charizard_ex",
        deck2="charizard_ex",
        symmetric=True,
        deck_build_mode=True,
    )
    assert len(plans) == 2
    assert plans[0].deck_build_mode is True
    assert plans[0].deck1 == "custom" and plans[0].deck2 == "custom"

    instr = _render_arena_instruction(plans[0], PlayerId.PLAYER1)
    assert "Phase 1: Blind Standard 60-Card Deck Building" in instr
    assert "ptcg submit-deck" in instr
    assert "charizard_ex" not in instr


def test_single_agent_and_arena_protocol_and_schema_parity(tmp_path: Path) -> None:
    """Verify Single-Agent and Two-Seat Arena expose identical REST, MCP, and payload contracts."""
    # Single-agent server (deck-building mode)
    sa_session = PTCGIndexedSession(
        GameSessionConfig(
            deck1="custom",
            deck2="charizard_ex",
            seed=1,
            agent_side="player1",
            opponent="random",
            deck_build_mode=True,
            outcome_path=tmp_path / "sa" / "outcome.json",
        )
    )
    sa_app = create_app(sa_session)
    sa_client = TestClient(sa_app)

    # Arena server (deck-building mode)
    ar_app = create_arena_app(admin_token="adm")
    ar_client = TestClient(ar_app)
    creds = ar_client.post(
        "/admin/matches",
        json={"match_id": "parity", "deck1": "custom", "deck2": "custom", "seed": 1, "deck_build_mode": True},
        headers={"Authorization": "Bearer adm"},
    ).json()
    p1_headers = {"Authorization": f"Bearer {creds['p1_token']}"}
    p2_headers = {"Authorization": f"Bearer {creds['p2_token']}"}

    # 1. Identical REST seat route sub-paths
    sa_api_paths = sorted(
        r.path for r in sa_app.routes if getattr(r, "path", "").startswith("/api/")
    )
    ar_api_paths = sorted(
        r.path.removeprefix("/matches/{match_id}")
        for r in ar_app.routes
        if getattr(r, "path", "").startswith("/matches/{match_id}/api/")
    )
    assert sa_api_paths == ar_api_paths

    # 2. Identical MCP tool schemas in deck-building mode
    sa_tools = sa_client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    ).json()["result"]["tools"]
    ar_tools = ar_client.post(
        f"/matches/parity/mcp/{creds['p1_token']}",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    ).json()["result"]["tools"]
    assert sa_tools == ar_tools

    # 3. Identical state & status JSON key sets in deck_building phase (including ?wait= param)
    sa_state_db = sa_client.get("/api/state?wait=0.05").json()
    ar_state_db = ar_client.get("/matches/parity/api/state?wait=0.05", headers=p1_headers).json()
    assert set(sa_state_db.keys()) == set(ar_state_db.keys())

    sa_status_db = sa_client.get("/api/status").json()
    ar_status_db = ar_client.get("/matches/parity/api/status", headers=p1_headers).json()
    assert set(sa_status_db.keys()) == set(ar_status_db.keys())
    assert sa_status_db["clock_remaining_sec"] is None
    assert ar_status_db["clock_remaining_sec"] is not None

    # 4. Identical playing state & outcome key sets after submitting valid 60-card decks
    sa_started = sa_client.post(
        "/api/deck/submit?wait=0.05", json={"deck": _ORACLE_CUSTOM_DECK}
    ).json()
    ar_client.post(
        "/matches/parity/api/deck/submit?wait=0.0",
        json={"deck": _ORACLE_CUSTOM_DECK},
        headers=p1_headers,
    )
    ar_client.post(
        "/matches/parity/api/deck/submit?wait=0.0",
        json={"deck": _ORACLE_CUSTOM_DECK},
        headers=p2_headers,
    )
    ar_p1 = ar_client.get("/matches/parity/api/state?wait=0.0", headers=p1_headers).json()
    ar_p2 = ar_client.get("/matches/parity/api/state?wait=0.0", headers=p2_headers).json()
    ar_active = ar_p1 if ar_p1.get("status") == "ready" else ar_p2
    assert set(sa_started.keys()) - {"deck_summary"} == set(ar_active.keys())

    # Arena outcome keys are a strict subset of Single-Agent outcome keys (Single-Agent adds only compat aliases)
    sa_out = sa_session.get_outcome()
    ar_out = ar_client.get(
        "/matches/parity/outcome?side=player1",
        headers={"Authorization": f"Bearer {creds['verifier_token']}"},
    ).json()
    assert set(ar_out.keys()).issubset(set(sa_out.keys()))
    assert set(sa_out.keys()) - set(ar_out.keys()) == {"opponent", "agent_deck_lines"}


def test_deck_build_timer_starts_on_first_pool_or_card_query_not_healthcheck(tmp_path: Path) -> None:
    """Calling /api/pool or /api/card starts deck_build_duration_sec; /health must not."""
    sa_session = PTCGIndexedSession(
        GameSessionConfig(
            deck1="custom",
            deck2="charizard_ex",
            seed=1,
            agent_side="player1",
            opponent="random",
            deck_build_mode=True,
            outcome_path=tmp_path / "outcome.json",
        )
    )
    client = TestClient(create_app(sa_session))

    # /health must not mark the agent as connected or start deck_build timer
    assert client.get("/health").status_code == 200
    assert sa_session.match._connected[PlayerId.PLAYER1] is False
    assert sa_session.match._deck_build_started_at[PlayerId.PLAYER1] is None

    # Calling /api/pool marks the seat connected and starts the deck-build timer
    assert client.get("/api/pool?category=energy").status_code == 200
    assert sa_session.match._connected[PlayerId.PLAYER1] is True
    assert sa_session.match._deck_build_started_at[PlayerId.PLAYER1] is not None

    time.sleep(0.08)
    res = client.post("/api/deck/submit", json={"deck": _ORACLE_CUSTOM_DECK}).json()
    assert res["ok"] is True
    assert sa_session.get_outcome()["deck_build_duration_sec"] >= 0.05



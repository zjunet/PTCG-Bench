"""Unit tests for Arena P0+P1 (Roster YAML, void isolation, mixed/frozen Glicko-2)
and the GitHub Public Leaderboard (pack, deterministic replay verify, rebuild).
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from ptcg.core.enums import PlayerId

from ptcgbench.bench.leaderboard import Leaderboard
from ptcgbench.harbor.arena import (
    PlayerSpec,
    build_match_plans,
    classify_match_validity,
    expand_env_vars,
    load_roster,
)
from ptcgbench.harbor.arena_session import ArenaMatchConfig, TwoSeatMatch
from ptcgbench.harbor.leaderboard_cli import (
    pack_arena_run,
    pack_single_agent_job,
    rebuild_public_leaderboard,
)
from ptcgbench.harbor.oracle_player import _score_action
from ptcgbench.harbor.replay_verifier import (
    verify_arena_match,
    verify_single_agent_match,
    verify_submission_dir,
)
from ptcgbench.harbor.session import GameSessionConfig, PTCGIndexedSession


def test_leaderboard_record_period_mixed_and_frozen_anchors(tmp_path: Path) -> None:
    lb = Leaderboard(
        ratings_file=tmp_path / "ratings.json",
        history_file=tmp_path / "history.json",
    )
    anchor = lb.get_or_create("anchor_bot")
    anchor.mu, anchor.phi = 1600.0, 80.0
    lb.get_or_create("contender")

    lb.record_period_mixed(
        win_loss=[("contender", "anchor_bot")],
        draws=[("contender", "anchor_bot")],
        frozen_ids={"anchor_bot"},
    )

    # Single period snapshot (not two!)
    assert len(lb.get_history()) == 1
    # Anchor kept frozen mu/phi while tracking W/L/D
    assert lb._ratings["anchor_bot"].mu == 1600.0
    assert lb._ratings["anchor_bot"].phi == 80.0
    assert lb._ratings["anchor_bot"].losses == 1
    assert lb._ratings["anchor_bot"].draws == 1
    # Contender rose above initial 1500 after 1.5/2 against 1600 anchor
    assert lb._ratings["contender"].mu > 1500.0
    assert lb._ratings["contender"].wins == 1
    assert lb._ratings["contender"].draws == 1


def test_roster_yaml_loading_env_expansion_and_anchored_matching(tmp_path: Path) -> None:
    roster_file = tmp_path / "roster.yaml"
    roster_file.write_text(
        """
deck: charizard_ex
seeds: [1, 5]
symmetric: true
concurrency: 2
retry_void: 1
players:
  - label: cc-deepseek
    agent: claude-code
    model: deepseek-chat
    env:
      ANTHROPIC_BASE_URL: "https://api.deepseek.com/anthropic"
      ANTHROPIC_API_KEY: "${TEST_SECRET_KEY}"
    agent_kwargs:
      max_turns: 80
  - label: anchor-oracle
    agent: oracle
    anchor: true
    frozen: true
  - label: anchor-oracle-2
    agent: oracle
    anchor: true
    frozen: true
""",
        encoding="utf-8",
    )
    cfg = load_roster(roster_file)
    assert cfg.deck == "charizard_ex"
    assert cfg.seeds == [1, 5]
    assert cfg.retry_void == 1
    assert len(cfg.players) == 3
    assert cfg.players[0].agent_kwargs == {"max_turns": 80}
    assert expand_env_vars(cfg.players[0].env["ANTHROPIC_API_KEY"], {"TEST_SECRET_KEY": "sk-123"}) == "sk-123"

    # Anchored matching: contender plays each anchor (2 pairs x 2 seeds x 2 sides = 8 matches);
    # the two anchors NEVER play each other.
    plans = build_match_plans(
        players=cfg.players,
        seeds=cfg.seeds,
        deck1=cfg.deck,
        deck2=cfg.deck,
        symmetric=cfg.symmetric,
    )
    assert len(plans) == 8
    for plan in plans:
        assert not (plan.p1.anchor and plan.p2.anchor)


def test_classify_match_validity() -> None:
    assert classify_match_validity(
        {"finished": True, "termination_reason": "game_finished"}
    ) == ("valid", None)
    assert classify_match_validity(
        {"finished": True, "termination_reason": "player2_clock_expired"}
    ) == ("valid", None)
    assert classify_match_validity(
        {
            "finished": True,
            "termination_reason": "player1_connect_timeout",
            "p1_harbor": {"exception": "AgentSetupTimeoutError"},
        }
    ) == ("void", "player1_AgentSetupTimeoutError")
    assert classify_match_validity(
        {
            "finished": True,
            "termination_reason": "player1_trial_exited_early",
            "p1_harbor_rc": 1,
            "player1": {"agent_decisions": 0},
        }
    ) == ("void", "player1_infra_crash_before_move")
    assert classify_match_validity(
        {
            "finished": True,
            "termination_reason": "player1_trial_exited_early",
            "p1_harbor_rc": 0,
            "player1": {"agent_decisions": 12},
        }
    ) == ("valid", None)


def _play_single_game_to_disk(tmp_path: Path, seed: int = 9) -> tuple[dict, Path]:
    log_path = tmp_path / "action_log.jsonl"
    out_path = tmp_path / "outcome.json"
    sess = PTCGIndexedSession(
        GameSessionConfig(
            deck1="charizard_ex",
            deck2="charizard_ex",
            seed=seed,
            agent_side="player1",
            opponent="random",
            outcome_path=out_path,
            action_log_path=log_path,
        )
    )
    st = sess.get_state()
    while not st["game_over"]:
        best = max(st["available_actions"], key=lambda a: (_score_action(a["description"], st), -a["id"]))
        st = sess.act(best["id"])
    return sess.get_outcome(), log_path


def _play_arena_game_to_disk(tmp_path: Path, seed: int = 5) -> tuple[dict, Path]:
    log_path = tmp_path / "action_log.jsonl"
    out_path = tmp_path / "outcome.json"
    match = TwoSeatMatch(
        ArenaMatchConfig(
            match_id="m01_s5_ab",
            deck1="charizard_ex",
            deck2="charizard_ex",
            seed=seed,
            p1_label="oracle_a",
            p2_label="oracle_b",
            outcome_path=out_path,
            action_log_path=log_path,
        )
    )

    def _play(side: PlayerId) -> None:
        st = match.get_state(side, wait_sec=5.0)
        while st.get("status") == "waiting":
            st = match.get_state(side, wait_sec=5.0)
        while not st.get("game_over"):
            best = max(st["available_actions"], key=lambda a: (_score_action(a["description"], st), -a["id"]))
            st = match.act(side, best["id"], wait_sec=5.0)
            while st.get("status") == "waiting":
                st = match.get_state(side, wait_sec=5.0)

    t1 = threading.Thread(target=_play, args=(PlayerId.PLAYER1,))
    t2 = threading.Thread(target=_play, args=(PlayerId.PLAYER2,))
    t1.start()
    t2.start()
    t1.join(timeout=30.0)
    t2.join(timeout=30.0)
    return match.get_outcome(None), log_path


def test_replay_verifier_detects_valid_and_tampered_submissions(tmp_path: Path) -> None:
    # 1. Single-agent valid replay
    single_dir = tmp_path / "single"
    report, log_path = _play_single_game_to_disk(single_dir, seed=9)
    res = verify_single_agent_match(report, log_path, match_id="s1", require_hash_seed_zero=False)
    assert res.passed is True, res.errors

    # Tampered outcome (forged result/prizes) must FAIL
    forged = dict(report)
    forged["prizes_taken"] = 0 if report["prizes_taken"] != 0 else 6
    res_forged = verify_single_agent_match(
        forged, log_path, match_id="s1_forged", require_hash_seed_zero=False
    )
    assert res_forged.passed is False
    assert any("prizes_taken" in e for e in res_forged.errors)

    # 2. Arena valid replay
    arena_dir = tmp_path / "arena"
    a_report, a_log = _play_arena_game_to_disk(arena_dir, seed=5)
    a_res = verify_arena_match(a_report, a_log, match_id="a1", require_hash_seed_zero=False)
    assert a_res.passed is True, a_res.errors

    # Tampered Arena winner must FAIL
    a_forged = dict(a_report)
    a_forged["winner_label"] = "fake_winner"
    a_res_forged = verify_arena_match(
        a_forged, a_log, match_id="a1_forged", require_hash_seed_zero=False
    )
    assert a_res_forged.passed is False
    assert any("winner_label" in e for e in a_res_forged.errors)


def test_pack_verify_and_rebuild_public_leaderboard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Build synthetic single-agent Harbor job & Arena run dirs
    harbor_job = tmp_path / "jobs" / "single_job"
    trial_ver = harbor_job / "ptcg-s9__abc" / "verifier"
    trial_ver.mkdir(parents=True)
    _play_single_game_to_disk(trial_ver, seed=9)

    arena_run = tmp_path / "jobs" / "arena_run"
    m_dir = arena_run / "matches" / "m01_s5_ab"
    m_dir.mkdir(parents=True)
    a_report, _ = _play_arena_game_to_disk(m_dir, seed=5)
    a_report["validity"] = "valid"
    (m_dir / "match_report.json").write_text(json.dumps(a_report, indent=2), encoding="utf-8")
    (arena_run / "arena_summary.json").write_text(
        json.dumps({"players": ["oracle_a", "oracle_b"], "matches": [a_report]}, indent=2),
        encoding="utf-8",
    )

    lb_root = tmp_path / "leaderboard"
    sub1 = pack_single_agent_job(
        harbor_job_dir=harbor_job,
        submissions_dir=lb_root / "submissions",
        submission_id="2026-12-22_test_single",
        agent_label="oracle_single",
        submitter="tester",
    )
    sub2 = pack_arena_run(
        arena_run_dir=arena_run,
        submissions_dir=lb_root / "submissions",
        submission_id="2026-12-22_test_arena",
        submitter="tester",
    )

    # Verify both submissions cleanly (set PYTHONHASHSEED=0 in test env for strict mode)
    monkeypatch.setenv("PYTHONHASHSEED", "0")
    assert verify_submission_dir(sub1, require_hash_seed_zero=True).passed is True
    assert verify_submission_dir(sub2, require_hash_seed_zero=True).passed is True

    payload = rebuild_public_leaderboard(lb_root, verify=True)
    assert payload["n_submissions"] == 2
    assert payload["n_verified_matches"] == 2
    assert (lb_root / "generated" / "ratings.json").exists()
    assert (lb_root / "generated" / "rating_history.json").exists()
    assert (lb_root / "generated" / "matches_ledger.jsonl").exists()
    assert (lb_root / "generated" / "LEADERBOARD.md").exists()
    agent_ids = {r["agent_id"] for r in payload["leaderboard"]}
    assert {"oracle_single", "baseline:random", "oracle_a", "oracle_b"}.issubset(agent_ids)

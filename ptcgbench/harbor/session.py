"""Single-Agent PTCG Harbor session built as a thin adapter over `TwoSeatMatch`.

Runs the exact same core state machine (`TwoSeatMatch`) as Two-Seat Arena Mode,
binding the opponent seat to an in-process bot (`random` or `charizard_heuristic`)
so Single-Agent and Arena share 100% identical game mechanics, Standard 60-card
deck-building rules, observations, status/state schemas, and outcome fields.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ptcg.core.enums import PlayerId

from ptcgbench.agents.base_agent import BaseAgent
from ptcgbench.agents.charizard_heuristic_agent import CharizardHeuristicAgent
from ptcgbench.agents.random_agent import RandomAgent
from ptcgbench.harbor.arena_session import ArenaMatchConfig, TwoSeatMatch, parse_player_side


@dataclass(frozen=True)
class GameSessionConfig:
    """Immutable configuration for one locked Single-Agent Harbor PTCG game."""

    deck1: str = "charizard_ex"
    deck2: str = "charizard_ex"
    seed: int = 1
    agent_side: str = "player1"  # "player1" | "player2"
    opponent: str = "random"  # "random" | "charizard_heuristic"
    max_steps: int = 500
    auto_single_action: bool = True
    max_illegal_actions: int = 100
    deck_build_mode: bool = False
    max_deck_submissions: int = 20
    deck_build_timeout_sec: float | None = None
    outcome_path: Path | None = None
    action_log_path: Path | None = None
    card_cache_path: Path | None = None

    @classmethod
    def from_env(cls) -> "GameSessionConfig":
        """Build configuration from PTCG_* environment variables."""
        deck = os.environ.get("PTCG_DECK", "charizard_ex")
        deck1 = os.environ.get("PTCG_DECK1", deck)
        deck2 = os.environ.get("PTCG_DECK2", deck)
        seed = int(os.environ.get("PTCG_SEED", "1"))
        agent_side = os.environ.get("PTCG_AGENT_SIDE", "player1").strip().lower()
        opponent = os.environ.get("PTCG_OPPONENT", "random").strip().lower()
        max_steps = int(os.environ.get("PTCG_MAX_STEPS", "500"))
        auto_single = os.environ.get("PTCG_AUTO_SINGLE_ACTION", "true").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        max_illegal = int(os.environ.get("PTCG_MAX_ILLEGAL_ACTIONS", "100"))
        deck_build_raw = os.environ.get("PTCG_DECK_BUILD_MODE", "false").strip().lower()
        deck_build_mode = deck_build_raw in {"1", "true", "yes"}
        max_deck_sub = int(os.environ.get("PTCG_MAX_DECK_SUBMISSIONS", "20"))
        deck_timeout_raw = os.environ.get("PTCG_DECK_BUILD_TIMEOUT_SEC", "").strip()
        deck_build_timeout = float(deck_timeout_raw) if deck_timeout_raw else None
        outcome_raw = os.environ.get("PTCG_OUTCOME_PATH")
        action_log_raw = os.environ.get("PTCG_ACTION_LOG_PATH")
        card_cache_raw = os.environ.get("PTCG_CARD_CACHE_PATH")
        return cls(
            deck1=deck1,
            deck2=deck2,
            seed=seed,
            agent_side=agent_side,
            opponent=opponent,
            max_steps=max_steps,
            auto_single_action=auto_single,
            max_illegal_actions=max_illegal,
            deck_build_mode=deck_build_mode,
            max_deck_submissions=max_deck_sub,
            deck_build_timeout_sec=deck_build_timeout,
            outcome_path=Path(outcome_raw) if outcome_raw else None,
            action_log_path=Path(action_log_raw) if action_log_raw else None,
            card_cache_path=Path(card_cache_raw) if card_cache_raw else None,
        )


def _build_opponent(opponent_type: str, seed: int) -> BaseAgent:
    if opponent_type == "random":
        return RandomAgent(seed=seed)
    if opponent_type == "charizard_heuristic":
        return CharizardHeuristicAgent(seed=seed)
    raise ValueError(
        f"Unsupported opponent type {opponent_type!r}. "
        "Supported: 'random', 'charizard_heuristic'."
    )


class PTCGIndexedSession:
    """Single-Agent PTCG referee session delegating all state logic to `TwoSeatMatch`."""

    def __init__(self, config: GameSessionConfig) -> None:
        self.config = config
        self.agent_player_id = parse_player_side(config.agent_side)
        self.opponent_player_id = (
            PlayerId.PLAYER2 if self.agent_player_id == PlayerId.PLAYER1 else PlayerId.PLAYER1
        )
        opponent_bot = _build_opponent(config.opponent, seed=config.seed + 10007)

        p1_label = (
            "agent"
            if self.agent_player_id == PlayerId.PLAYER1
            else f"baseline:{config.opponent}"
        )
        p2_label = (
            "agent"
            if self.agent_player_id == PlayerId.PLAYER2
            else f"baseline:{config.opponent}"
        )

        arena_cfg = ArenaMatchConfig(
            match_id=f"single_{config.opponent}_{self.agent_player_id.name.lower()}_s{config.seed}",
            deck1=config.deck1,
            deck2=config.deck2,
            seed=config.seed,
            p1_label=p1_label,
            p2_label=p2_label,
            max_steps=config.max_steps,
            auto_single_action=config.auto_single_action,
            max_illegal_actions=config.max_illegal_actions,
            move_timeout_sec=None,
            player_clock_sec=None,
            connect_timeout_sec=None,
            deck_build_mode=config.deck_build_mode,
            deck_build_timeout_sec=config.deck_build_timeout_sec,
            max_deck_submissions=config.max_deck_submissions,
            # Preserve exact historical hidden-pick RNG stream for deterministic replay compatibility.
            hidden_pick_rng_offset=20261,
            outcome_path=config.outcome_path,
            action_log_path=config.action_log_path,
            card_cache_path=config.card_cache_path,
        )
        self.match = TwoSeatMatch(
            arena_cfg,
            bot_seats={self.opponent_player_id: opponent_bot},
            persist_perspective=self.agent_player_id,
            custom_deck_filenames={self.agent_player_id: "agent_deck.txt"},
            extra_outcome_fields={"opponent": config.opponent},
            single_agent_compat=True,
        )

    @property
    def deck_build_mode(self) -> bool:
        return self.match.needs_deck_build(self.agent_player_id)

    def get_state(self, *, wait_sec: float = 0.0) -> dict[str, Any]:
        return self.match.get_state(self.agent_player_id, wait_sec=wait_sec)

    def act(self, action_id: int, *, wait_sec: float = 0.0) -> dict[str, Any]:
        return self.match.act(self.agent_player_id, action_id, wait_sec=wait_sec)

    def list_card_pool(
        self,
        *,
        category: str = "all",
        subtype: str = "",
        search: str = "",
    ) -> dict[str, Any]:
        return self.match.list_card_pool(
            category=category,
            subtype=subtype,
            search=search,
            side=self.agent_player_id,
        )

    def submit_deck(self, deck_input: Any, *, wait_sec: float = 0.0) -> dict[str, Any]:
        return self.match.submit_deck(self.agent_player_id, deck_input, wait_sec=wait_sec)

    def query_card(self, card_id: str) -> dict[str, Any]:
        return self.match.query_card(card_id, side=self.agent_player_id)

    def get_deck(self) -> dict[str, Any]:
        return self.match.get_deck(self.agent_player_id)

    def query_discard(self, player: str = "me") -> dict[str, Any]:
        return self.match.query_discard(self.agent_player_id, player)

    def get_history(self, last_n: int = 20) -> dict[str, Any]:
        return self.match.get_history(self.agent_player_id, last_n)

    def get_status(self) -> dict[str, Any]:
        return self.match.get_status(self.agent_player_id)

    def get_outcome(self) -> dict[str, Any]:
        return self.match.get_outcome(self.agent_player_id)

    def forfeit(self, reason: str = "forfeit") -> dict[str, Any]:
        self.match.forfeit(self.agent_player_id, reason=reason)
        return self.match.get_outcome(self.agent_player_id)

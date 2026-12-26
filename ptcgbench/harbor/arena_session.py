"""Unified PTCG Harbor match engine supporting both Two-Seat Arena and Single-Agent modes.

`TwoSeatMatch` is the single source of truth for:
  - Standard 60-card deck-building phase (`phase="deck_building"`) with blind barrier
  - Gameplay phase (`phase="playing"`) with strict single-perspective observations
  - Optional in-process bot seats (`bot_seats`) for synchronous Single-Agent mode
  - Condition-based long-polling (`wait_sec`) for live Two-Seat Arena synchronization
  - Optional chess-clock, per-move timeout, connect timeout, deck-build timeout, and forfeit
  - Unified outcome, status, state, history, and deterministic action-log persistence
"""

from __future__ import annotations

import json
import random
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ptcg.core.enums import PlayerId
from ptcg.core.envs import PokemonTCG
from ptcg.utils.load_deck import _resolve_deck_path

from ptcgbench.agents.base_agent import BaseAgent
from ptcgbench.agents.interfaces.observer import StateObserver
from ptcgbench.agents.tools.card_query import CardQueryTool
from ptcgbench.harbor.deck_builder import (
    get_card_pool,
    is_deck_build_spec,
    validate_standard_deck,
)
from ptcgbench.harbor.formatting import (
    build_compact_player,
    build_deck_info,
    format_action,
    query_card_payload,
    render_board_text,
)


def _other_side(side: PlayerId) -> PlayerId:
    return PlayerId.PLAYER2 if side == PlayerId.PLAYER1 else PlayerId.PLAYER1


def parse_player_side(side: str) -> PlayerId:
    normalized = side.strip().lower()
    if normalized in {"player1", "p1", "1"}:
        return PlayerId.PLAYER1
    if normalized in {"player2", "p2", "2"}:
        return PlayerId.PLAYER2
    raise ValueError(f"Unsupported side {side!r}. Use 'player1' or 'player2'.")


def _resolve_deck(deck_name: str) -> str:
    candidate = Path(deck_name)
    if candidate.exists():
        return str(candidate)
    return str(_resolve_deck_path(deck_name))


@dataclass(frozen=True)
class ArenaMatchConfig:
    """Configuration for one PTCG Harbor match (Two-Seat Arena or Single-Agent)."""

    match_id: str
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
    hidden_pick_rng_offset: int = 30379
    outcome_path: Path | None = None
    action_log_path: Path | None = None
    card_cache_path: Path | None = None


class TwoSeatMatch:
    """Thread-safe unified PTCG match state machine for Arena and Single-Agent modes."""

    def __init__(
        self,
        config: ArenaMatchConfig,
        *,
        bot_seats: dict[PlayerId, BaseAgent] | None = None,
        persist_perspective: PlayerId | None = None,
        custom_deck_filenames: dict[PlayerId, str] | None = None,
        extra_outcome_fields: dict[str, Any] | None = None,
        single_agent_compat: bool = False,
    ) -> None:
        self.config = config
        self._bot_seats: dict[PlayerId, BaseAgent] = dict(bot_seats or {})
        for bot in self._bot_seats.values():
            bot.reset()
        self._persist_perspective: PlayerId | None = persist_perspective
        self._custom_deck_filenames: dict[PlayerId, str] = custom_deck_filenames or {
            PlayerId.PLAYER1: "p1_deck.txt",
            PlayerId.PLAYER2: "p2_deck.txt",
        }
        self._extra_outcome_fields: dict[str, Any] = dict(extra_outcome_fields or {})
        self._single_agent_compat: bool = bool(single_agent_compat)

        self.seat_tokens: dict[PlayerId, str] = {
            PlayerId.PLAYER1: secrets.token_urlsafe(24),
            PlayerId.PLAYER2: secrets.token_urlsafe(24),
        }
        self._token_to_side: dict[str, PlayerId] = {
            tok: side for side, tok in self.seat_tokens.items()
        }
        self.verifier_token: str = secrets.token_urlsafe(24)

        self._cond = threading.Condition()
        self._rng = random.Random(config.seed + config.hidden_pick_rng_offset)
        self._observer = StateObserver()
        self._card_query = CardQueryTool(cache_path=config.card_cache_path)

        # In-process bot seats always use their configured fixed deck rather than interactive deck building.
        self._needs_deck_build: dict[PlayerId, bool] = {
            PlayerId.PLAYER1: (PlayerId.PLAYER1 not in self._bot_seats)
            and bool(config.deck_build_mode or is_deck_build_spec(config.deck1)),
            PlayerId.PLAYER2: (PlayerId.PLAYER2 not in self._bot_seats)
            and bool(config.deck_build_mode or is_deck_build_spec(config.deck2)),
        }
        self.deck_build_mode: bool = any(self._needs_deck_build.values())
        self._phase: str = "deck_building" if self.deck_build_mode else "playing"

        self._deck_args: dict[PlayerId, Any] = {PlayerId.PLAYER1: None, PlayerId.PLAYER2: None}
        self._deck_infos: dict[PlayerId, dict[str, Any] | None] = {
            PlayerId.PLAYER1: None,
            PlayerId.PLAYER2: None,
        }
        self._custom_deck_lines: dict[PlayerId, list[str] | None] = {
            PlayerId.PLAYER1: None,
            PlayerId.PLAYER2: None,
        }
        self._deck_submitted: dict[PlayerId, bool] = {
            PlayerId.PLAYER1: not self._needs_deck_build[PlayerId.PLAYER1],
            PlayerId.PLAYER2: not self._needs_deck_build[PlayerId.PLAYER2],
        }

        if not self._needs_deck_build[PlayerId.PLAYER1]:
            d1_path = _resolve_deck(config.deck1)
            self._deck_args[PlayerId.PLAYER1] = d1_path
            self._deck_infos[PlayerId.PLAYER1] = build_deck_info(d1_path, self._card_query)
        if not self._needs_deck_build[PlayerId.PLAYER2]:
            d2_path = _resolve_deck(config.deck2)
            self._deck_args[PlayerId.PLAYER2] = d2_path
            self._deck_infos[PlayerId.PLAYER2] = build_deck_info(d2_path, self._card_query)

        now = time.time()
        self._created_at = now
        self._finished_at: float | None = None
        self._decision_started_at: float | None = None
        self._total_steps = 0
        self._termination_reason: str | None = None
        self._forfeit_winner: PlayerId | None = None
        self._history: list[dict[str, Any]] = []

        self._connected: dict[PlayerId, bool] = {
            PlayerId.PLAYER1: PlayerId.PLAYER1 in self._bot_seats,
            PlayerId.PLAYER2: PlayerId.PLAYER2 in self._bot_seats,
        }
        self._deck_build_started_at: dict[PlayerId, float | None] = {
            PlayerId.PLAYER1: None,
            PlayerId.PLAYER2: None,
        }
        self._deck_submitted_at: dict[PlayerId, float | None] = {
            PlayerId.PLAYER1: None,
            PlayerId.PLAYER2: None,
        }
        self._invalid_deck_submissions: dict[PlayerId, int] = {
            PlayerId.PLAYER1: 0,
            PlayerId.PLAYER2: 0,
        }
        self._decisions: dict[PlayerId, int] = {PlayerId.PLAYER1: 0, PlayerId.PLAYER2: 0}
        self._illegal_actions: dict[PlayerId, int] = {PlayerId.PLAYER1: 0, PlayerId.PLAYER2: 0}
        self._auto_steps: dict[PlayerId, int] = {PlayerId.PLAYER1: 0, PlayerId.PLAYER2: 0}
        self._clock_remaining: dict[PlayerId, float | None] = {
            PlayerId.PLAYER1: (
                float(config.player_clock_sec) if config.player_clock_sec is not None else None
            ),
            PlayerId.PLAYER2: (
                float(config.player_clock_sec) if config.player_clock_sec is not None else None
            ),
        }
        self._last_executed: dict[PlayerId, str | None] = {
            PlayerId.PLAYER1: None,
            PlayerId.PLAYER2: None,
        }
        self._auto_executed_since_last: dict[PlayerId, list[str]] = {
            PlayerId.PLAYER1: [],
            PlayerId.PLAYER2: [],
        }
        self._opponent_actions_since_last: dict[PlayerId, list[str]] = {
            PlayerId.PLAYER1: [],
            PlayerId.PLAYER2: [],
        }

        self._env: PokemonTCG | None = None
        self._obs: Any = None
        self._done: bool = False
        self._info: dict[str, Any] = {}
        self._match_card_ids: set[str] = set()

        if self._phase == "playing":
            self._start_engine_locked()
        else:
            self._persist_outcome_locked()

    # ------------------------------------------------------------------
    # Authentication & mode helpers
    # ------------------------------------------------------------------

    def resolve_seat(self, token: str) -> PlayerId | None:
        return self._token_to_side.get(token)

    def is_valid_verifier(self, token: str) -> bool:
        return secrets.compare_digest(token, self.verifier_token)

    def needs_deck_build(self, side: PlayerId) -> bool:
        return self._needs_deck_build[side]

    def has_bot_opponent(self, side: PlayerId) -> bool:
        return _other_side(side) in self._bot_seats

    # ------------------------------------------------------------------
    # Public seat-facing operations (shared identically by Arena & Single-Agent)
    # ------------------------------------------------------------------

    def list_card_pool(
        self,
        *,
        category: str = "all",
        subtype: str = "",
        search: str = "",
        side: PlayerId | None = None,
    ) -> dict[str, Any]:
        with self._cond:
            if side is not None:
                self._mark_connected_locked(side)
            return get_card_pool(
                self._card_query,
                category=category,
                subtype=subtype,
                search=search,
            )

    def submit_deck(
        self,
        side: PlayerId,
        deck_input: Any,
        *,
        wait_sec: float = 25.0,
    ) -> dict[str, Any]:
        with self._cond:
            self._mark_connected_locked(side)
            self._check_clocks_locked()

            if not self._needs_deck_build[side]:
                if self._phase == "playing" and self._env is not None:
                    return self._build_state_payload_locked(
                        side,
                        ok=False,
                        message="Your seat uses a pre-assigned deck; deck submission is not enabled.",
                        include_transition=False,
                    )
                return self._build_deck_building_payload_locked(
                    side,
                    ok=False,
                    message="Your seat uses a pre-assigned deck; call `ptcg state` to wait for the match.",
                )

            if self._is_game_over():
                return self._build_terminal_payload_locked(
                    side,
                    ok=False,
                    message="Match is already over. Do not submit a deck.",
                    include_transition=False,
                )

            if self._deck_submitted[side]:
                if self._phase == "deck_building":
                    return self._build_waiting_payload_locked(
                        side,
                        waiting_reason="deck_building",
                        message="Your deck is already locked. Waiting for opponent to submit their deck...",
                    )
                return self._build_state_payload_locked(
                    side,
                    ok=False,
                    message="Your deck is already locked for this match. Continue playing with `ptcg act`.",
                    include_transition=False,
                )

            res = validate_standard_deck(
                deck_input,
                self._card_query,
                deck_name=f"{side.name.lower()}_custom",
            )
            if not res.ok:
                self._invalid_deck_submissions[side] += 1
                self._append_log(
                    {
                        "event": "deck_submission_failed",
                        "side": side.name.lower(),
                        "attempt": self._invalid_deck_submissions[side],
                        "total_cards": res.total_cards,
                        "errors": res.errors,
                    }
                )
                if self._invalid_deck_submissions[side] >= self.config.max_deck_submissions:
                    reason = (
                        "max_invalid_deck_submissions"
                        if self._single_agent_compat
                        else f"{side.name.lower()}_max_invalid_deck_submissions"
                    )
                    self._forfeit_locked(side, reason, log_forfeit=(not self._single_agent_compat))
                    self._persist_outcome_locked()
                    self._cond.notify_all()
                else:
                    self._persist_outcome_locked()
                return self._build_deck_building_payload_locked(
                    side,
                    ok=False,
                    message=res.format_errors(),
                    errors=res.errors,
                )

            # Accept and lock valid 60-card deck for this seat.
            self._custom_deck_lines[side] = list(res.deck_lines)
            self._deck_args[side] = list(res.deck_lines)
            self._deck_infos[side] = res.deck_info
            self._deck_submitted[side] = True
            self._deck_submitted_at[side] = time.time()
            self._persist_custom_deck_file_locked(side)
            self._append_log(
                {
                    "event": "deck_submitted",
                    "side": side.name.lower(),
                    "deck_lines": list(res.deck_lines),
                    "summary": res.summary,
                }
            )

            # Barrier: start the match as soon as BOTH seats have decks ready.
            if all(self._deck_submitted.values()):
                self._phase = "playing"
                self._start_engine_locked()
                self._cond.notify_all()
            else:
                self._persist_outcome_locked()
                self._cond.notify_all()

            accept_msg = (
                f"Deck accepted ({res.summary['pokemon_count']} Pokémon, "
                f"{res.summary['trainer_count']} Trainer, "
                f"{res.summary['energy_count']} Energy)."
            )

            if self._is_game_over():
                payload = self._build_terminal_payload_locked(
                    side, ok=True, message=accept_msg, include_transition=True
                )
                payload["deck_summary"] = res.summary
                return payload

            if self._phase == "playing" and self._current_turn() == side:
                payload = self._build_state_payload_locked(
                    side,
                    ok=True,
                    message=f"{accept_msg} Match started!",
                    include_transition=True,
                )
                payload["deck_summary"] = res.summary
                return payload

            # Wait transparently until opponent finishes deck building (if needed) and it is our turn.
            ready = self._wait_for_turn_or_gameover_locked(side, wait_sec)
            if not ready:
                waiting_reason = (
                    "deck_building" if self._phase == "deck_building" else "turn"
                )
                payload = self._build_waiting_payload_locked(
                    side,
                    waiting_reason=waiting_reason,
                    message=(
                        f"{accept_msg} Waiting for opponent to finish building their deck..."
                        if waiting_reason == "deck_building"
                        else f"{accept_msg} Match started! Waiting for opponent's turn..."
                    ),
                )
                payload["deck_summary"] = res.summary
                return payload

            if self._is_game_over():
                payload = self._build_terminal_payload_locked(
                    side, ok=True, message=accept_msg, include_transition=True
                )
                payload["deck_summary"] = res.summary
                return payload

            payload = self._build_state_payload_locked(
                side,
                ok=True,
                message=f"{accept_msg} Match started!",
                include_transition=True,
            )
            payload["deck_summary"] = res.summary
            return payload

    def get_state(self, side: PlayerId, *, wait_sec: float = 25.0) -> dict[str, Any]:
        with self._cond:
            self._mark_connected_locked(side)
            self._check_clocks_locked()

            if self._is_game_over():
                return self._build_terminal_payload_locked(
                    side, ok=True, message=None, include_transition=True
                )

            if self._phase == "deck_building" and not self._deck_submitted[side]:
                return self._build_deck_building_payload_locked(side, ok=True, message=None)

            ready = self._wait_for_turn_or_gameover_locked(side, wait_sec)
            if not ready:
                waiting_reason = (
                    "deck_building" if self._phase == "deck_building" else "turn"
                )
                return self._build_waiting_payload_locked(
                    side, waiting_reason=waiting_reason
                )

            if self._is_game_over():
                return self._build_terminal_payload_locked(
                    side, ok=True, message=None, include_transition=True
                )
            return self._build_state_payload_locked(
                side, ok=True, message=None, include_transition=True
            )

    def act(self, side: PlayerId, action_id: int, *, wait_sec: float = 25.0) -> dict[str, Any]:
        with self._cond:
            self._mark_connected_locked(side)
            self._check_clocks_locked()

            if self._is_game_over():
                return self._build_terminal_payload_locked(
                    side,
                    ok=False,
                    message="Game is already over. Do not call act again; you can finish now.",
                    include_transition=False,
                )

            if self._phase == "deck_building":
                if not self._deck_submitted[side]:
                    return self._build_deck_building_payload_locked(
                        side,
                        ok=False,
                        message=(
                            "Cannot execute gameplay actions during deck_building phase. "
                            "Browse cards with `ptcg pool` and submit a valid 60-card deck with `ptcg submit-deck` first."
                        ),
                    )
                return self._build_waiting_payload_locked(
                    side,
                    waiting_reason="deck_building",
                    message="Waiting for opponent to submit their deck before gameplay begins.",
                )

            current_turn = self._current_turn()
            if current_turn != side:
                return {
                    "ok": False,
                    "phase": self._phase,
                    "status": "not_your_turn",
                    "your_turn": False,
                    "game_over": False,
                    "message": (
                        f"It is currently {current_turn.name}'s turn, not {side.name}'s turn. "
                        "Call state to wait for your turn."
                    ),
                    "rendered": (
                        f"ERROR: It is currently {current_turn.name}'s turn, not {side.name}'s turn."
                    ),
                }

            available = self._current_available_actions()
            if (
                not isinstance(action_id, int)
                or isinstance(action_id, bool)
                or action_id < 0
                or action_id >= len(available)
            ):
                self._illegal_actions[side] += 1
                self._append_log(
                    {
                        "event": "illegal_action",
                        "side": side.name.lower(),
                        "turn": self._turn_number(),
                        "step": self._total_steps,
                        "action_id": action_id,
                    }
                )
                if self._illegal_actions[side] >= self.config.max_illegal_actions:
                    reason = (
                        "max_illegal_actions_exceeded"
                        if self._single_agent_compat
                        else f"{side.name.lower()}_max_illegal_actions"
                    )
                    self._forfeit_locked(side, reason, log_forfeit=(not self._single_agent_compat))
                    self._cond.notify_all()
                self._persist_outcome_locked()
                return self._build_state_payload_locked(
                    side,
                    ok=False,
                    message=f"Invalid action_id {action_id!r}: must be an integer in [0, {len(available) - 1}].",
                    include_transition=False,
                )

            # Deduct elapsed thinking time from active player's chess clock (if enabled).
            now = time.time()
            if self._decision_started_at is not None and self._clock_remaining[side] is not None:
                elapsed = max(0.0, now - self._decision_started_at)
                self._clock_remaining[side] = max(0.0, self._clock_remaining[side] - elapsed)
            self._decision_started_at = None

            action = available[action_id]
            action_nl = self._format_single_action(action, available)
            other = _other_side(side)

            # Reset caller's transition buffers for the upcoming turn cycle.
            self._last_executed[side] = action_nl
            self._auto_executed_since_last[side] = []
            self._opponent_actions_since_last[side] = []

            assert self._env is not None
            self._obs, _reward, self._done, self._info = self._env.step(action)
            self._total_steps += 1
            self._decisions[side] += 1
            self._opponent_actions_since_last[other].append(action_nl)

            entry = {
                "event": "agent_action",
                "side": side.name.lower(),
                "turn": self._turn_number(),
                "step": self._total_steps,
                "action_id": action_id,
                "action": action_nl,
            }
            self._history.append(entry)
            self._append_log(entry)

            self._advance_auto_locked()
            self._persist_outcome_locked()
            self._cond.notify_all()

            if self._is_game_over() or self._current_turn() == side:
                return self._build_state_payload_locked(
                    side, ok=True, message=None, include_transition=True
                )

            # Turn passed to external opponent — transparently long-poll until our turn or game over.
            ready = self._wait_for_turn_or_gameover_locked(side, wait_sec)
            if not ready:
                return self._build_waiting_payload_locked(side, executed_action=action_nl)
            return self._build_state_payload_locked(
                side, ok=True, message=None, include_transition=True
            )

    def query_card(self, card_id: str, *, side: PlayerId | None = None) -> dict[str, Any]:
        with self._cond:
            if side is not None:
                self._mark_connected_locked(side)
            preferred = self._match_card_ids if self._phase == "playing" else None
            return query_card_payload(
                self._card_query,
                card_id,
                preferred_ids=preferred,
            )

    def get_deck(self, side: PlayerId) -> dict[str, Any]:
        with self._cond:
            self._mark_connected_locked(side)
            info = self._deck_infos[side]
            if info is None:
                return {
                    "ok": False,
                    "deck_name": "unsubmitted",
                    "total_cards": 0,
                    "entries": [],
                    "card_ids": [],
                    "text": (
                        "No deck submitted yet. Use `ptcg pool` to browse playable cards "
                        "and `ptcg submit-deck` to lock in your Standard 60-card deck."
                    ),
                }
            return dict(info)

    def query_discard(self, side: PlayerId, player: str = "me") -> dict[str, Any]:
        with self._cond:
            self._mark_connected_locked(side)
            target = player.strip().lower()
            if target not in {"me", "opponent"}:
                return {
                    "ok": False,
                    "player": target,
                    "cards": [],
                    "text": "Invalid player parameter. Use 'me' or 'opponent'.",
                }
            if self._env is None:
                return {
                    "ok": True,
                    "player": target,
                    "cards": [],
                    "text": "Match has not started yet (still in deck_building phase); discard pile is empty.",
                }
            my_player, opp_player = self._get_players_for(side)
            player_obj = my_player if target == "me" else opp_player
            cards = [{"id": c.id, "name": c.name} for c in player_obj.discard]
            label = "Your" if target == "me" else "Opponent's"
            if not cards:
                text = f"{label} discard pile is empty."
            else:
                lines = [f"{label} discard pile ({len(cards)} cards):"]
                for card in cards:
                    lines.append(f"  - {card['name']} ({card['id']})")
                text = "\n".join(lines)
            return {"ok": True, "player": target, "cards": cards, "text": text}

    def get_history(self, side: PlayerId, last_n: int = 20) -> dict[str, Any]:
        with self._cond:
            self._mark_connected_locked(side)
            limit = max(1, min(int(last_n), 200))
            items = self._history[-limit:]
            if not items:
                text = "No actions recorded yet."
            else:
                lines = [f"Recent actions (last {len(items)} of {len(self._history)}):"]
                for item in items:
                    is_me = item.get("side") == side.name.lower()
                    tag = "YOU" if is_me else "OPP"
                    if item["event"] == "auto_action":
                        tag += "(auto)"
                    lines.append(
                        f"  [step {item['step']} | turn {item['turn']}] {tag}: {item['action']}"
                    )
                text = "\n".join(lines)
            return {
                "ok": True,
                "total_events": len(self._history),
                "events": items,
                "text": text,
            }

    def get_status(self, side: PlayerId) -> dict[str, Any]:
        with self._cond:
            self._mark_connected_locked(side)
            self._check_clocks_locked()
            outcome = self._compute_side_outcome_locked(side)
            rem = self._clock_remaining[side]
            return {
                "ok": True,
                "phase": self._phase,
                "deck_build_mode": self._needs_deck_build[side],
                "deck_submitted": self._deck_submitted[side],
                "opponent_deck_submitted": self._deck_submitted[_other_side(side)],
                "invalid_deck_submissions": self._invalid_deck_submissions[side],
                "game_over": outcome["finished"],
                "your_turn": (
                    (not outcome["finished"])
                    and (self._phase == "playing")
                    and (self._current_turn() == side)
                ),
                "turn_number": self._turn_number(),
                "total_steps": self._total_steps,
                "agent_decisions": outcome["agent_decisions"],
                "illegal_actions": outcome["illegal_actions"],
                "agent_prizes_remaining": outcome["agent_prizes_remaining"],
                "opponent_prizes_remaining": outcome["opponent_prizes_remaining"],
                "clock_remaining_sec": round(rem, 1) if rem is not None else None,
                "result": outcome["result"],
                "termination_reason": outcome["termination_reason"],
            }

    # ------------------------------------------------------------------
    # Admin & verifier operations
    # ------------------------------------------------------------------

    def forfeit(self, side: PlayerId, reason: str = "forfeit") -> dict[str, Any]:
        with self._cond:
            if not self._is_game_over():
                self._forfeit_locked(side, reason)
                self._persist_outcome_locked()
                self._cond.notify_all()
            return self._compute_match_summary_locked()

    def get_outcome(self, side: PlayerId | None = None) -> dict[str, Any]:
        with self._cond:
            self._check_clocks_locked()
            if side is None:
                return self._compute_match_summary_locked()
            return self._compute_side_outcome_locked(side)

    # ------------------------------------------------------------------
    # Internal engine, clock, and synchronization helpers
    # ------------------------------------------------------------------

    def _start_engine_locked(self) -> None:
        d1_info = self._deck_infos[PlayerId.PLAYER1]
        d2_info = self._deck_infos[PlayerId.PLAYER2]
        assert d1_info is not None and d2_info is not None
        self._match_card_ids = set(d1_info["card_ids"]) | set(d2_info["card_ids"])
        random.seed(self.config.seed)
        self._env = PokemonTCG(
            seed=self.config.seed,
            deck1=self._deck_args[PlayerId.PLAYER1],
            deck2=self._deck_args[PlayerId.PLAYER2],
            record_game=False,
        )
        self._obs, _reward, self._done, self._info = self._env.reset()
        self._advance_auto_locked()
        self._persist_outcome_locked()

    def _is_game_over(self) -> bool:
        return bool(self._done or self._termination_reason is not None)

    def _current_turn(self) -> PlayerId | None:
        return self._info.get("turn")

    def _current_available_actions(self) -> list[Any]:
        return list(self._info.get("raw_available_actions", []))

    def _turn_number(self) -> int:
        if self._env is None:
            return 0
        state = self._obs if hasattr(self._obs, "player1") else self._env.gamestate
        return int(getattr(state, "turn_number", 0))

    def _get_players_for(self, side: PlayerId):
        assert self._env is not None
        state = self._obs if hasattr(self._obs, "player1") else self._env.gamestate
        if side == PlayerId.PLAYER1:
            return state.player1, state.player2
        return state.player2, state.player1

    def _mark_connected_locked(self, side: PlayerId) -> None:
        now = time.time()
        if not self._connected[side]:
            self._connected[side] = True
        if (
            self._phase == "deck_building"
            and not self._deck_submitted[side]
            and self._deck_build_started_at[side] is None
        ):
            self._deck_build_started_at[side] = now
        if (
            self._phase == "playing"
            and not self._is_game_over()
            and self._current_turn() == side
            and self._decision_started_at is None
        ):
            self._decision_started_at = now

    def _check_clocks_locked(self) -> None:
        if self._is_game_over():
            return
        now = time.time()

        if self._phase == "deck_building":
            for side in (PlayerId.PLAYER1, PlayerId.PLAYER2):
                if self._deck_submitted[side]:
                    continue
                if not self._connected[side]:
                    if (
                        self.config.connect_timeout_sec is not None
                        and now - self._created_at > self.config.connect_timeout_sec
                    ):
                        self._forfeit_locked(side, f"{side.name.lower()}_connect_timeout")
                        self._persist_outcome_locked()
                        self._cond.notify_all()
                        return
                elif self.config.deck_build_timeout_sec is not None:
                    started = self._deck_build_started_at[side] or self._created_at
                    if now - started > self.config.deck_build_timeout_sec:
                        reason = (
                            "deck_build_timeout"
                            if self._single_agent_compat
                            else f"{side.name.lower()}_deck_build_timeout"
                        )
                        self._forfeit_locked(
                            side, reason, log_forfeit=(not self._single_agent_compat)
                        )
                        self._persist_outcome_locked()
                        self._cond.notify_all()
                        return
            return

        active = self._current_turn()
        if active is None or active in self._bot_seats:
            return
        if not self._connected[active]:
            if (
                self.config.connect_timeout_sec is not None
                and now - self._created_at > self.config.connect_timeout_sec
            ):
                self._forfeit_locked(active, f"{active.name.lower()}_connect_timeout")
                self._persist_outcome_locked()
                self._cond.notify_all()
            return

        if self._decision_started_at is None:
            self._decision_started_at = now
            return

        elapsed = now - self._decision_started_at
        if self.config.move_timeout_sec is not None and elapsed > self.config.move_timeout_sec:
            self._forfeit_locked(active, f"{active.name.lower()}_move_timeout")
            self._persist_outcome_locked()
            self._cond.notify_all()
        elif (
            self._clock_remaining[active] is not None
            and self._clock_remaining[active] - elapsed <= 0
        ):
            self._clock_remaining[active] = 0.0
            self._forfeit_locked(active, f"{active.name.lower()}_clock_expired")
            self._persist_outcome_locked()
            self._cond.notify_all()

    def _forfeit_locked(
        self, losing_side: PlayerId, reason: str, *, log_forfeit: bool = True
    ) -> None:
        self._done = True
        self._forfeit_winner = _other_side(losing_side)
        self._termination_reason = reason
        self._finished_at = time.time()
        if log_forfeit:
            self._append_log(
                {
                    "event": "forfeit",
                    "losing_side": losing_side.name.lower(),
                    "winner_side": self._forfeit_winner.name.lower(),
                    "reason": reason,
                }
            )

    def _wait_for_turn_or_gameover_locked(self, side: PlayerId, wait_sec: float) -> bool:
        deadline = time.time() + max(0.0, float(wait_sec))
        while True:
            self._check_clocks_locked()
            if self._is_game_over():
                return True
            if self._phase == "playing" and self._current_turn() == side:
                if self._decision_started_at is None:
                    self._decision_started_at = time.time()
                return True
            remaining = deadline - time.time()
            if remaining <= 0:
                return False
            self._cond.wait(timeout=min(remaining, 1.0))

    def _advance_auto_locked(self) -> None:
        """Advance in-process bot seats, hidden prompts, and forced single actions."""
        assert self._env is not None
        while not self._is_game_over():
            if self._total_steps >= self.config.max_steps:
                self._done = True
                self._termination_reason = "max_steps_reached"
                self._finished_at = time.time()
                return

            available = self._current_available_actions()
            if not available:
                self._done = True
                self._termination_reason = "no_available_actions"
                self._finished_at = time.time()
                return

            turn = self._current_turn()
            if turn is None:
                return
            other = _other_side(turn)

            # In-process bot seat (Single-Agent mode): step synchronously without consuming
            # the external player's hidden-pick RNG stream.
            bot = self._bot_seats.get(turn)
            if bot is not None:
                action = bot.predict(self._obs, self._info)
                action_nl = format_action(action, self._card_query)
                self._step_bot_locked(turn, other, action, action_nl)
                continue

            prompt = self._info.get("prompt")
            if prompt and getattr(prompt, "hidden", False):
                action = self._rng.choice(available)
                action_nl = f"[hidden pick] {format_action(action, self._card_query)}"
                self._step_auto_locked(turn, other, action, action_nl)
                continue

            if self.config.auto_single_action and len(available) == 1:
                action = available[0]
                action_nl = f"[only legal action] {format_action(action, self._card_query)}"
                self._step_auto_locked(turn, other, action, action_nl)
                continue

            # Reached a genuine interactive decision for external seat `turn`.
            if self._connected[turn]:
                self._decision_started_at = time.time()
            else:
                self._decision_started_at = None
            return

        if self._finished_at is None:
            self._finished_at = time.time()
        if self._termination_reason is None:
            self._termination_reason = "game_finished"

    def _step_bot_locked(
        self, turn: PlayerId, other: PlayerId, action: Any, action_nl: str
    ) -> None:
        assert self._env is not None
        self._obs, _reward, self._done, self._info = self._env.step(action)
        self._total_steps += 1
        self._decisions[turn] += 1
        self._opponent_actions_since_last[other].append(action_nl)
        entry = {
            "event": "opponent_action",
            "side": turn.name.lower(),
            "turn": self._turn_number(),
            "step": self._total_steps,
            "action": action_nl,
        }
        self._history.append(entry)
        self._append_log(entry)

    def _step_auto_locked(
        self, turn: PlayerId, other: PlayerId, action: Any, action_nl: str
    ) -> None:
        assert self._env is not None
        self._obs, _reward, self._done, self._info = self._env.step(action)
        self._total_steps += 1
        self._auto_steps[turn] += 1
        self._auto_executed_since_last[turn].append(action_nl)
        self._opponent_actions_since_last[other].append(action_nl)
        entry = {
            "event": "auto_action",
            "side": turn.name.lower(),
            "turn": self._turn_number(),
            "step": self._total_steps,
            "action": action_nl,
        }
        self._history.append(entry)
        self._append_log(entry)

    # ------------------------------------------------------------------
    # Observation & rendering (strictly single-perspective per seat)
    # ------------------------------------------------------------------

    def _format_single_action(self, action: Any, all_actions: list[Any]) -> str:
        return format_action(action, self._card_query)

    def _build_terminal_payload_locked(
        self,
        side: PlayerId,
        *,
        ok: bool,
        message: str | None,
        include_transition: bool,
    ) -> dict[str, Any]:
        if self._env is None:
            return self._build_deck_building_payload_locked(side, ok=ok, message=message)
        return self._build_state_payload_locked(
            side, ok=ok, message=message, include_transition=include_transition
        )

    def _build_waiting_payload_locked(
        self,
        side: PlayerId,
        *,
        executed_action: str | None = None,
        waiting_reason: str = "turn",
        message: str | None = None,
    ) -> dict[str, Any]:
        default_msg = (
            "Waiting for opponent to finish building their 60-card deck..."
            if waiting_reason == "deck_building"
            else "Waiting for opponent to finish their turn..."
        )
        msg = message or default_msg
        rem = self._clock_remaining[side]
        return {
            "ok": True,
            "phase": self._phase,
            "status": "waiting",
            "waiting_reason": waiting_reason,
            "deck_build_mode": self._needs_deck_build[side],
            "deck_submitted": self._deck_submitted[side],
            "your_turn": False,
            "clock_remaining_sec": round(rem, 1) if rem is not None else None,
            "game_over": False,
            "agent_side": side.name.lower(),
            "turn_number": self._turn_number(),
            "total_steps": self._total_steps,
            "executed_action": executed_action,
            "message": msg,
            "rendered": msg,
        }

    def _build_deck_building_payload_locked(
        self,
        side: PlayerId,
        *,
        ok: bool,
        message: str | None,
        errors: list[str] | None = None,
    ) -> dict[str, Any]:
        outcome = self._compute_side_outcome_locked(side)
        game_over = outcome["finished"]
        lines: list[str] = []
        if message:
            prefix = "ERROR: " if not ok else "INFO: "
            lines.append(f"{prefix}{message}")
            lines.append("")

        lines.append(f"=== DECK BUILDING PHASE === | Side: {side.name}")
        if game_over:
            lines.append("")
            lines.append("=== GAME OVER ===")
            lines.append(
                f"Result: {outcome['result'].upper()} (win={outcome['win']}) | "
                f"Reason: {outcome['termination_reason']}"
            )
        else:
            remaining_attempts = max(
                0, self.config.max_deck_submissions - self._invalid_deck_submissions[side]
            )
            timeout_note = (
                f" | Deck-build timeout: {int(self.config.deck_build_timeout_sec)}s"
                if self.config.deck_build_timeout_sec is not None
                else ""
            )
            lines.extend(
                [
                    "Build and submit a valid Standard 60-card Pokemon TCG deck before the match starts.",
                    "Rules:",
                    "  - Exact 60 cards total (all card IDs must be from the playable engine pool).",
                    "  - At least 1 Basic Pokémon.",
                    "  - At most 4 copies per card name (Basic Energy cards have no copy limit).",
                    "  - At most 1 Radiant Pokémon total per deck.",
                    "  - At most 1 ACE SPEC card total per deck.",
                    "",
                    "Commands / MCP Tools:",
                    "  - Browse card pool: `ptcg pool [--category pokemon|trainer|energy] [--search <kw>]` / `ptcg_list_card_pool()`",
                    "  - Inspect card details: `ptcg card <id_or_name>` / `ptcg_query_card(card_id)`",
                    "  - Submit deck: `ptcg submit-deck --file deck.txt` (or `--deck \"4 PAF-007\\n...\"`) / `ptcg_submit_deck(deck)`",
                    f"  - Remaining submission attempts: {remaining_attempts}{timeout_note}",
                ]
            )

        rem = self._clock_remaining[side]
        return {
            "ok": ok,
            "phase": self._phase,
            "status": "game_over" if game_over else "deck_building",
            "deck_build_mode": self._needs_deck_build[side],
            "deck_submitted": self._deck_submitted[side],
            "opponent_deck_submitted": self._deck_submitted[_other_side(side)],
            "invalid_deck_submissions": self._invalid_deck_submissions[side],
            "your_turn": False,
            "message": message,
            "errors": list(errors) if errors else [],
            "game_over": game_over,
            "agent_side": side.name.lower(),
            "turn_number": 0,
            "total_steps": 0,
            "agent_decisions": 0,
            "clock_remaining_sec": round(rem, 1) if rem is not None else None,
            "available_actions": [],
            "state": None,
            "outcome": outcome if game_over else None,
            "rendered": "\n".join(lines),
        }

    def _build_state_payload_locked(
        self,
        side: PlayerId,
        *,
        ok: bool,
        message: str | None,
        include_transition: bool = True,
    ) -> dict[str, Any]:
        assert self._env is not None
        state = self._obs if hasattr(self._obs, "player1") else self._env.gamestate
        my_player, opp_player = self._get_players_for(side)
        outcome = self._compute_side_outcome_locked(side)
        game_over = outcome["finished"]
        is_my_turn = (not game_over) and (self._current_turn() == side)
        available = self._current_available_actions() if is_my_turn else []
        indexed_actions = [
            {"id": idx, "description": format_action(act, self._card_query)}
            for idx, act in enumerate(available)
        ]
        choosing_card = bool(self._info.get("is_choosing_card", False)) and is_my_turn
        choosing_tips = self._observer._get_choosing_tips(self._info) if is_my_turn else ""
        rem = self._clock_remaining[side]

        payload: dict[str, Any] = {
            "ok": ok,
            "phase": self._phase,
            "status": "game_over" if game_over else "ready",
            "deck_build_mode": self._needs_deck_build[side],
            "deck_submitted": self._deck_submitted[side],
            "your_turn": is_my_turn,
            "message": message,
            "game_over": game_over,
            "agent_side": side.name.lower(),
            "turn_number": int(getattr(state, "turn_number", 0)),
            "total_steps": self._total_steps,
            "agent_decisions": self._decisions[side],
            "clock_remaining_sec": round(rem, 1) if rem is not None else None,
            "executed_action": self._last_executed[side] if include_transition else None,
            "auto_executed": list(self._auto_executed_since_last[side]) if include_transition else [],
            "opponent_actions": (
                list(self._opponent_actions_since_last[side]) if include_transition else []
            ),
            "choosing_card": choosing_card,
            "choosing_tips": choosing_tips,
            "state": {
                "stadium": state.stadium[0].name if getattr(state, "stadium", None) else None,
                "my": build_compact_player(
                    my_player, include_hand=True, card_query=self._card_query
                ),
                "opponent": build_compact_player(
                    opp_player, include_hand=False, card_query=self._card_query
                ),
            },
            "available_actions": indexed_actions,
            "outcome": outcome if game_over else None,
        }
        payload["rendered"] = render_board_text(side=side, payload=payload)
        return payload

    # ------------------------------------------------------------------
    # Outcomes & persistence
    # ------------------------------------------------------------------

    def _winner_player_locked(self) -> PlayerId | None:
        if self._forfeit_winner is not None:
            return self._forfeit_winner
        if self._env is None:
            return None
        return self._info.get("winner") or getattr(self._env, "winner", None)

    def _compute_side_outcome_locked(self, side: PlayerId) -> dict[str, Any]:
        other = _other_side(side)
        if self._env is None:
            my_prizes = 6
            opp_prizes = 6
        else:
            my_player, opp_player = self._get_players_for(side)
            my_prizes = len(my_player.prize)
            opp_prizes = len(opp_player.prize)
        prizes_taken = 6 - my_prizes
        opp_prizes_taken = 6 - opp_prizes
        prize_diff = opp_prizes - my_prizes

        finished = self._is_game_over()
        winner = self._winner_player_locked()
        winner_side = winner.name.lower() if winner is not None else None

        if not finished:
            result = "in_progress"
            win_score = 0.0
        elif winner == side:
            result = "win"
            win_score = 1.0
        elif winner == other:
            result = "loss"
            win_score = 0.0
        else:
            result = "draw"
            win_score = 0.5

        dec = self._decisions[side]
        ill = self._illegal_actions[side]
        total_attempts = dec + ill
        legal_rate = (dec / total_attempts) if total_attempts > 0 else 1.0
        duration = (self._finished_at or time.time()) - self._created_at
        if self.config.player_clock_sec is not None and self._clock_remaining[side] is not None:
            clock_used: float | None = round(
                self.config.player_clock_sec - self._clock_remaining[side], 3
            )
        else:
            clock_used = None

        db_start = self._deck_build_started_at[side] or self._created_at
        if not self._needs_deck_build[side]:
            deck_build_dur = 0.0
        elif self._deck_submitted_at[side] is not None:
            deck_build_dur = round(max(0.0, self._deck_submitted_at[side] - db_start), 3)
        else:
            deck_build_dur = round(max(0.0, (self._finished_at or time.time()) - db_start), 3)

        payload: dict[str, Any] = {
            "match_id": self.config.match_id,
            "finished": finished,
            "phase": self._phase,
            "result": result,
            "win": win_score,
            "winner_side": winner_side,
            "agent_side": side.name.lower(),
            "agent_label": (
                self.config.p1_label if side == PlayerId.PLAYER1 else self.config.p2_label
            ),
            "opponent_label": (
                self.config.p2_label if side == PlayerId.PLAYER1 else self.config.p1_label
            ),
            "deck1": self.config.deck1,
            "deck2": self.config.deck2,
            "deck_build_mode": self._needs_deck_build[side],
            "deck_submitted": self._deck_submitted[side],
            "invalid_deck_submissions": self._invalid_deck_submissions[side],
            "deck_build_duration_sec": deck_build_dur,
            "seed": self.config.seed,
            "agent_prizes_remaining": my_prizes,
            "opponent_prizes_remaining": opp_prizes,
            "prizes_taken": prizes_taken,
            "opponent_prizes_taken": opp_prizes_taken,
            "prize_diff": prize_diff,
            "total_steps": self._total_steps,
            "agent_decisions": dec,
            "opponent_decisions": self._decisions[other],
            "opponent_steps": self._decisions[other],
            "auto_steps": self._auto_steps[side],
            "illegal_actions": ill,
            "legal_action_rate": round(legal_rate, 4),
            "clock_used_sec": clock_used,
            "turn_number": self._turn_number(),
            "termination_reason": self._termination_reason,
            "duration_sec": round(duration, 3),
        }
        if self._custom_deck_lines[side] is not None:
            lines = list(self._custom_deck_lines[side])
            payload["deck_lines"] = lines
            if self._single_agent_compat:
                payload["agent_deck_lines"] = lines
        if self._extra_outcome_fields:
            payload.update(self._extra_outcome_fields)
        return payload

    def _compute_match_summary_locked(self) -> dict[str, Any]:
        p1 = self._compute_side_outcome_locked(PlayerId.PLAYER1)
        p2 = self._compute_side_outcome_locked(PlayerId.PLAYER2)
        winner = self._winner_player_locked()
        if not self._is_game_over():
            winner_label = None
        elif winner == PlayerId.PLAYER1:
            winner_label = self.config.p1_label
        elif winner == PlayerId.PLAYER2:
            winner_label = self.config.p2_label
        else:
            winner_label = "draw"

        return {
            "match_id": self.config.match_id,
            "finished": self._is_game_over(),
            "phase": self._phase,
            "deck_build_mode": self.deck_build_mode,
            "winner_side": winner.name.lower() if winner is not None else None,
            "winner_label": winner_label,
            "p1_label": self.config.p1_label,
            "p2_label": self.config.p2_label,
            "deck1": self.config.deck1,
            "deck2": self.config.deck2,
            "seed": self.config.seed,
            "total_steps": self._total_steps,
            "turn_number": self._turn_number(),
            "termination_reason": self._termination_reason,
            "duration_sec": p1["duration_sec"],
            "player1": p1,
            "player2": p2,
        }

    def _persist_custom_deck_file_locked(self, side: PlayerId) -> None:
        lines = self._custom_deck_lines[side]
        if self.config.outcome_path is None or lines is None:
            return
        fname = self._custom_deck_filenames.get(
            side, "p1_deck.txt" if side == PlayerId.PLAYER1 else "p2_deck.txt"
        )
        deck_file = self.config.outcome_path.parent / fname
        deck_file.parent.mkdir(parents=True, exist_ok=True)
        deck_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _persist_outcome_locked(self) -> None:
        if self.config.outcome_path is None:
            return
        self.config.outcome_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.config.outcome_path.with_suffix(".json.tmp")
        data = (
            self._compute_side_outcome_locked(self._persist_perspective)
            if self._persist_perspective is not None
            else self._compute_match_summary_locked()
        )
        tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp_path.replace(self.config.outcome_path)

    def _append_log(self, event: dict[str, Any]) -> None:
        if self.config.action_log_path is None:
            return
        self.config.action_log_path.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": round(time.time(), 3), **event}
        with open(self.config.action_log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

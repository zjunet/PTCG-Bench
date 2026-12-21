"""Two-seat synchronized PTCG match engine for bidirectional Harbor Arena battles.

Two external agents (P1 and P2) connect over HTTP/MCP using separate seat tokens.
Turn synchronization is handled transparently via Condition-based long-polling:
calling `get_state` or `act` blocks until it is the caller's turn again (or until
a poll window expires and returns status='waiting' for transparent client retry),
while chess-clock, per-move timeout, and explicit forfeit prevent deadlocks.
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

from ptcgbench.agents.interfaces.observer import StateObserver
from ptcgbench.agents.interfaces.schema import PlayerObservation, StateObservation
from ptcgbench.agents.tools.card_query import CardQueryTool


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
    """Configuration for a single two-seat PTCG Arena match."""

    match_id: str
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
    outcome_path: Path | None = None
    action_log_path: Path | None = None
    card_cache_path: Path | None = None


class TwoSeatMatch:
    """Thread-safe synchronized PTCG match for two independent external agents."""

    def __init__(self, config: ArenaMatchConfig) -> None:
        self.config = config
        self.seat_tokens: dict[PlayerId, str] = {
            PlayerId.PLAYER1: secrets.token_urlsafe(24),
            PlayerId.PLAYER2: secrets.token_urlsafe(24),
        }
        self._token_to_side: dict[str, PlayerId] = {
            tok: side for side, tok in self.seat_tokens.items()
        }
        self.verifier_token: str = secrets.token_urlsafe(24)

        self._cond = threading.Condition()
        self._rng = random.Random(config.seed + 30379)
        self._observer = StateObserver()
        self._card_query = CardQueryTool(cache_path=config.card_cache_path)

        deck1_path = _resolve_deck(config.deck1)
        deck2_path = _resolve_deck(config.deck2)
        random.seed(config.seed)
        self._env = PokemonTCG(
            seed=config.seed,
            deck1=deck1_path,
            deck2=deck2_path,
            record_game=False,
        )

        now = time.time()
        self._created_at = now
        self._finished_at: float | None = None
        self._decision_started_at: float | None = None
        self._total_steps = 0
        self._termination_reason: str | None = None
        self._forfeit_winner: PlayerId | None = None
        self._history: list[dict[str, Any]] = []

        self._connected: dict[PlayerId, bool] = {
            PlayerId.PLAYER1: False,
            PlayerId.PLAYER2: False,
        }
        self._decisions: dict[PlayerId, int] = {PlayerId.PLAYER1: 0, PlayerId.PLAYER2: 0}
        self._illegal_actions: dict[PlayerId, int] = {PlayerId.PLAYER1: 0, PlayerId.PLAYER2: 0}
        self._auto_steps: dict[PlayerId, int] = {PlayerId.PLAYER1: 0, PlayerId.PLAYER2: 0}
        self._clock_remaining: dict[PlayerId, float] = {
            PlayerId.PLAYER1: float(config.player_clock_sec),
            PlayerId.PLAYER2: float(config.player_clock_sec),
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

        self._obs, _reward, self._done, self._info = self._env.reset()
        self._advance_auto_locked()
        self._persist_outcome_locked()

    # ------------------------------------------------------------------
    # Authentication helpers
    # ------------------------------------------------------------------

    def resolve_seat(self, token: str) -> PlayerId | None:
        return self._token_to_side.get(token)

    def is_valid_verifier(self, token: str) -> bool:
        return secrets.compare_digest(token, self.verifier_token)

    # ------------------------------------------------------------------
    # Public seat-facing operations
    # ------------------------------------------------------------------

    def get_state(self, side: PlayerId, *, wait_sec: float = 25.0) -> dict[str, Any]:
        with self._cond:
            self._mark_connected_locked(side)
            ready = self._wait_for_turn_or_gameover_locked(side, wait_sec)
            if not ready:
                return self._build_waiting_payload_locked(side)
            return self._build_state_payload_locked(side, ok=True, message=None)

    def act(self, side: PlayerId, action_id: int, *, wait_sec: float = 25.0) -> dict[str, Any]:
        with self._cond:
            self._mark_connected_locked(side)
            self._check_clocks_locked()

            if self._is_game_over():
                return self._build_state_payload_locked(
                    side,
                    ok=False,
                    message="Game is already over. Do not call act again; you can finish now.",
                )

            current_turn = self._current_turn()
            if current_turn != side:
                return {
                    "ok": False,
                    "status": "not_your_turn",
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
                    self._forfeit_locked(side, f"{side.name.lower()}_max_illegal_actions")
                self._persist_outcome_locked()
                return self._build_state_payload_locked(
                    side,
                    ok=False,
                    message=f"Invalid action_id {action_id!r}: must be an integer in [0, {len(available) - 1}].",
                )

            # Deduct elapsed thinking time from active player's chess clock.
            now = time.time()
            if self._decision_started_at is not None:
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
                return self._build_state_payload_locked(side, ok=True, message=None)

            # Turn passed to opponent — transparently long-poll until our turn or game over.
            ready = self._wait_for_turn_or_gameover_locked(side, wait_sec)
            if not ready:
                return self._build_waiting_payload_locked(side, executed_action=action_nl)
            return self._build_state_payload_locked(side, ok=True, message=None)

    def query_card(self, card_id: str) -> dict[str, Any]:
        with self._cond:
            normalized = card_id.strip()
            data = self._card_query.query(normalized)
            if data is None:
                return {
                    "ok": False,
                    "card_id": normalized,
                    "text": f"Card not found in offline cache: {normalized}",
                    "data": None,
                }
            return {
                "ok": True,
                "card_id": normalized,
                "text": self._card_query.format_result(data),
                "data": data,
            }

    def query_discard(self, side: PlayerId, player: str = "me") -> dict[str, Any]:
        with self._cond:
            target = player.strip().lower()
            if target not in {"me", "opponent"}:
                return {
                    "ok": False,
                    "player": target,
                    "cards": [],
                    "text": "Invalid player parameter. Use 'me' or 'opponent'.",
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
            self._check_clocks_locked()
            outcome = self._compute_side_outcome_locked(side)
            return {
                "ok": True,
                "game_over": outcome["finished"],
                "your_turn": (not outcome["finished"]) and (self._current_turn() == side),
                "turn_number": self._turn_number(),
                "total_steps": self._total_steps,
                "agent_decisions": outcome["agent_decisions"],
                "illegal_actions": outcome["illegal_actions"],
                "agent_prizes_remaining": outcome["agent_prizes_remaining"],
                "opponent_prizes_remaining": outcome["opponent_prizes_remaining"],
                "clock_remaining_sec": round(self._clock_remaining[side], 1),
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

    def _is_game_over(self) -> bool:
        return bool(self._done or self._termination_reason is not None)

    def _current_turn(self) -> PlayerId | None:
        return self._info.get("turn")

    def _current_available_actions(self) -> list[Any]:
        return list(self._info.get("raw_available_actions", []))

    def _turn_number(self) -> int:
        state = self._obs if hasattr(self._obs, "player1") else self._env.gamestate
        return int(getattr(state, "turn_number", 0))

    def _get_players_for(self, side: PlayerId):
        state = self._obs if hasattr(self._obs, "player1") else self._env.gamestate
        if side == PlayerId.PLAYER1:
            return state.player1, state.player2
        return state.player2, state.player1

    def _mark_connected_locked(self, side: PlayerId) -> None:
        if not self._connected[side]:
            self._connected[side] = True
        if (
            not self._is_game_over()
            and self._current_turn() == side
            and self._decision_started_at is None
        ):
            self._decision_started_at = time.time()

    def _check_clocks_locked(self) -> None:
        if self._is_game_over():
            return
        active = self._current_turn()
        if active is None:
            return
        now = time.time()
        if not self._connected[active]:
            if now - self._created_at > self.config.connect_timeout_sec:
                self._forfeit_locked(active, f"{active.name.lower()}_connect_timeout")
                self._persist_outcome_locked()
                self._cond.notify_all()
            return

        if self._decision_started_at is None:
            self._decision_started_at = now
            return

        elapsed = now - self._decision_started_at
        if elapsed > self.config.move_timeout_sec:
            self._forfeit_locked(active, f"{active.name.lower()}_move_timeout")
            self._persist_outcome_locked()
            self._cond.notify_all()
        elif self._clock_remaining[active] - elapsed <= 0:
            self._clock_remaining[active] = 0.0
            self._forfeit_locked(active, f"{active.name.lower()}_clock_expired")
            self._persist_outcome_locked()
            self._cond.notify_all()

    def _forfeit_locked(self, losing_side: PlayerId, reason: str) -> None:
        self._done = True
        self._forfeit_winner = _other_side(losing_side)
        self._termination_reason = reason
        self._finished_at = time.time()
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
            if self._is_game_over() or self._current_turn() == side:
                if (
                    not self._is_game_over()
                    and self._current_turn() == side
                    and self._decision_started_at is None
                ):
                    self._decision_started_at = time.time()
                return True
            remaining = deadline - time.time()
            if remaining <= 0:
                return False
            self._cond.wait(timeout=min(remaining, 1.0))

    def _advance_auto_locked(self) -> None:
        """Auto-resolve hidden prompts and forced single actions for whichever side is active."""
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

            prompt = self._info.get("prompt")
            if prompt and getattr(prompt, "hidden", False):
                action = self._rng.choice(available)
                action_nl = f"[hidden pick] {action.to_nl()}"
                self._step_auto_locked(turn, other, action, action_nl)
                continue

            if self.config.auto_single_action and len(available) == 1:
                action = available[0]
                action_nl = f"[only legal action] {action.to_nl()}"
                self._step_auto_locked(turn, other, action, action_nl)
                continue

            # Reached a genuine interactive decision for `turn`.
            if self._connected[turn]:
                self._decision_started_at = time.time()
            else:
                self._decision_started_at = None
            return

        if self._finished_at is None:
            self._finished_at = time.time()
        if self._termination_reason is None:
            self._termination_reason = "game_finished"

    def _step_auto_locked(
        self, turn: PlayerId, other: PlayerId, action: Any, action_nl: str
    ) -> None:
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
        formatted = self._observer._build_available_actions(all_actions)
        for candidate, text in zip(all_actions, formatted):
            if candidate is action:
                return text
        return action.to_nl()

    def _build_waiting_payload_locked(
        self, side: PlayerId, *, executed_action: str | None = None
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "waiting",
            "game_over": False,
            "agent_side": side.name.lower(),
            "turn_number": self._turn_number(),
            "total_steps": self._total_steps,
            "executed_action": executed_action,
            "message": "Waiting for opponent to finish their turn...",
            "rendered": "Waiting for opponent to finish their turn...",
        }

    def _build_safe_observation_locked(self, side: PlayerId) -> StateObservation:
        state = self._obs if hasattr(self._obs, "player1") else self._env.gamestate
        my_player, opp_player = self._get_players_for(side)
        is_my_turn = (not self._is_game_over()) and (self._current_turn() == side)
        available = self._current_available_actions() if is_my_turn else []
        available_nl = self._observer._build_available_actions(available)
        return StateObservation(
            turn=state.turn.name.lower() if getattr(state, "turn", None) else "none",
            turn_number=int(getattr(state, "turn_number", 0)),
            timestep=int(getattr(state, "timestep", 0)),
            my=self._observer._build_player_obs(my_player, reveal_hand=True),
            opponent=self._observer._build_player_obs(opp_player, reveal_hand=False),
            stadium=state.stadium[0].name if getattr(state, "stadium", None) else None,
            choosing_card=bool(self._info.get("is_choosing_card", False)) and is_my_turn,
            choosing_tips=(
                self._observer._get_choosing_tips(self._info) if is_my_turn else ""
            ),
            opponent_last_turn_actions=list(self._opponent_actions_since_last[side]),
            available_actions=available_nl,
        )

    def _build_state_payload_locked(
        self,
        side: PlayerId,
        *,
        ok: bool,
        message: str | None,
    ) -> dict[str, Any]:
        obs = self._build_safe_observation_locked(side)
        indexed_actions = [
            {"id": idx, "description": desc} for idx, desc in enumerate(obs.available_actions)
        ]
        outcome = self._compute_side_outcome_locked(side)
        game_over = outcome["finished"]

        payload: dict[str, Any] = {
            "ok": ok,
            "status": "game_over" if game_over else "ready",
            "message": message,
            "game_over": game_over,
            "agent_side": side.name.lower(),
            "turn_number": obs.turn_number,
            "total_steps": self._total_steps,
            "agent_decisions": self._decisions[side],
            "clock_remaining_sec": round(self._clock_remaining[side], 1),
            "executed_action": self._last_executed[side],
            "auto_executed": list(self._auto_executed_since_last[side]),
            "opponent_actions": list(self._opponent_actions_since_last[side]),
            "choosing_card": obs.choosing_card,
            "choosing_tips": obs.choosing_tips,
            "state": {
                "stadium": obs.stadium,
                "my": self._compact_player(obs.my, include_hand=True),
                "opponent": self._compact_player(obs.opponent, include_hand=False),
            },
            "available_actions": indexed_actions,
            "outcome": outcome if game_over else None,
        }
        payload["rendered"] = self._render_compact_text(side, payload, obs)
        return payload

    def _compact_player(self, player: PlayerObservation, *, include_hand: bool) -> dict[str, Any]:
        def _compact_pokemon(p) -> dict[str, Any]:
            item: dict[str, Any] = {
                "name": p.name,
                "id": p.id,
                "hp": p.hp,
                "energy": list(p.energy),
            }
            if p.damage_counters:
                item["damage_counters"] = p.damage_counters
            if p.tools:
                item["tools"] = list(p.tools)
            return item

        data: dict[str, Any] = {
            "active": [_compact_pokemon(p) for p in player.active],
            "bench": [_compact_pokemon(p) for p in player.bench],
            "hand_count": player.hand_count,
            "deck_count": player.deck_count,
            "prize_count": player.prize_count,
            "discard_count": player.discard_count,
            "energy_played": player.energy_played,
            "supporter_played": player.supporter_played,
            "retreated": player.retreated,
        }
        if include_hand:
            data["hand"] = [{"name": c.name, "id": c.id} for c in player.hand]
        return data

    def _render_compact_text(
        self, side: PlayerId, payload: dict[str, Any], obs: StateObservation
    ) -> str:
        lines: list[str] = []

        if payload["message"]:
            prefix = "ERROR: " if not payload["ok"] else "INFO: "
            lines.append(f"{prefix}{payload['message']}")

        if payload["executed_action"]:
            lines.append(f"Executed: {payload['executed_action']}")
        if payload["auto_executed"]:
            lines.append("Auto-executed:")
            for item in payload["auto_executed"]:
                lines.append(f"  - {item}")
        if payload["opponent_actions"]:
            lines.append(f"Opponent actions ({len(payload['opponent_actions'])}):")
            for item in payload["opponent_actions"][-12:]:
                lines.append(f"  - {item}")
            if len(payload["opponent_actions"]) > 12:
                lines.append(
                    f"  ... ({len(payload['opponent_actions']) - 12} earlier opponent actions omitted; use history)"
                )

        my = obs.my
        opp = obs.opponent
        lines.append(
            f"Turn {obs.turn_number} | Side: {side.name} | "
            f"Prizes left: You {my.prize_count} vs Opp {opp.prize_count} | "
            f"Deck: You {my.deck_count} vs Opp {opp.deck_count} | "
            f"Discard: You {my.discard_count} vs Opp {opp.discard_count} | "
            f"Stadium: {obs.stadium or 'None'}"
        )

        flags: list[str] = []
        if my.energy_played:
            flags.append("energy_attached")
        if my.supporter_played:
            flags.append("supporter_used")
        if my.retreated:
            flags.append("retreated")
        if flags:
            lines.append(f"Turn flags: {', '.join(flags)}")

        def _fmt_poke(p) -> str:
            parts = [f"{p.name} ({p.id}) HP={p.hp}"]
            if p.damage_counters:
                parts.append(f"dmg_cnt={p.damage_counters}")
            if p.energy:
                parts.append(f"Energy=[{', '.join(p.energy)}]")
            if p.tools:
                parts.append(f"Tools=[{', '.join(p.tools)}]")
            return " ".join(parts)

        your_active = ", ".join(_fmt_poke(p) for p in my.active) if my.active else "Empty"
        your_bench = ", ".join(_fmt_poke(p) for p in my.bench) if my.bench else "Empty"
        your_hand = (
            ", ".join(f"{c.name} ({c.id})" for c in my.hand) if my.hand else "Empty"
        )
        opp_active = ", ".join(_fmt_poke(p) for p in opp.active) if opp.active else "Empty"
        opp_bench = ", ".join(_fmt_poke(p) for p in opp.bench) if opp.bench else "Empty"

        lines.append(f"Your Active: {your_active}")
        lines.append(f"Your Bench ({len(my.bench)}): {your_bench}")
        lines.append(f"Your Hand ({my.hand_count}): {your_hand}")
        lines.append(f"Opp Active: {opp_active}")
        lines.append(f"Opp Bench ({len(opp.bench)}): {opp_bench}")
        lines.append(f"Opp Hand: {opp.hand_count} cards (hidden)")

        if payload["game_over"]:
            outcome = payload["outcome"]
            lines.append("")
            lines.append("=== GAME OVER ===")
            lines.append(
                f"Result: {outcome['result'].upper()} (win={outcome['win']}) | "
                f"Prizes left: You {outcome['agent_prizes_remaining']} vs "
                f"Opp {outcome['opponent_prizes_remaining']} | "
                f"Steps: {outcome['total_steps']} (your decisions: {outcome['agent_decisions']}) | "
                f"Reason: {outcome['termination_reason']}"
            )
            return "\n".join(lines)

        if obs.choosing_card:
            lines.append(f"CARD SELECTION PROMPT: {obs.choosing_tips}")

        lines.append(f"Available Actions ({len(payload['available_actions'])}):")
        for act in payload["available_actions"]:
            lines.append(f"  [{act['id']}] {act['description']}")

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Outcomes & persistence
    # ------------------------------------------------------------------

    def _winner_player_locked(self) -> PlayerId | None:
        if self._forfeit_winner is not None:
            return self._forfeit_winner
        return self._info.get("winner") or getattr(self._env, "winner", None)

    def _compute_side_outcome_locked(self, side: PlayerId) -> dict[str, Any]:
        other = _other_side(side)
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
        clock_used = round(self.config.player_clock_sec - self._clock_remaining[side], 3)

        return {
            "match_id": self.config.match_id,
            "finished": finished,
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
            "seed": self.config.seed,
            "agent_prizes_remaining": my_prizes,
            "opponent_prizes_remaining": opp_prizes,
            "prizes_taken": prizes_taken,
            "opponent_prizes_taken": opp_prizes_taken,
            "prize_diff": prize_diff,
            "total_steps": self._total_steps,
            "agent_decisions": dec,
            "opponent_decisions": self._decisions[other],
            "auto_steps": self._auto_steps[side],
            "illegal_actions": ill,
            "legal_action_rate": round(legal_rate, 4),
            "clock_used_sec": clock_used,
            "turn_number": self._turn_number(),
            "termination_reason": self._termination_reason,
            "duration_sec": round(duration, 3),
        }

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

    def _persist_outcome_locked(self) -> None:
        if self.config.outcome_path is None:
            return
        self.config.outcome_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.config.outcome_path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(self._compute_match_summary_locked(), indent=2), encoding="utf-8"
        )
        tmp_path.replace(self.config.outcome_path)

    def _append_log(self, event: dict[str, Any]) -> None:
        if self.config.action_log_path is None:
            return
        self.config.action_log_path.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": round(time.time(), 3), **event}
        with open(self.config.action_log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

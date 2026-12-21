"""Stateful single-game PTCG session for Harbor indexed interaction mode.

Wraps PokemonTCG + an internal opponent agent behind a strict, single-perspective
indexed action interface so external Harbor agents can play via MCP or CLI
without ever accessing raw engine internals, opponent hidden zones, or reset hooks.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ptcg.core.enums import PlayerId
from ptcg.core.envs import PokemonTCG
from ptcg.utils.load_deck import _resolve_deck_path

from ptcgbench.agents.base_agent import BaseAgent
from ptcgbench.agents.charizard_heuristic_agent import CharizardHeuristicAgent
from ptcgbench.agents.interfaces.observer import StateObserver
from ptcgbench.agents.interfaces.schema import PlayerObservation, StateObservation
from ptcgbench.agents.random_agent import RandomAgent
from ptcgbench.agents.tools.card_query import CardQueryTool


@dataclass(frozen=True)
class GameSessionConfig:
    """Immutable configuration for one locked Harbor PTCG game."""

    deck1: str = "charizard_ex"
    deck2: str = "charizard_ex"
    seed: int = 1
    agent_side: str = "player1"  # "player1" | "player2"
    opponent: str = "random"  # "random" | "charizard_heuristic"
    max_steps: int = 500
    auto_single_action: bool = True
    max_illegal_actions: int = 100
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
            outcome_path=Path(outcome_raw) if outcome_raw else None,
            action_log_path=Path(action_log_raw) if action_log_raw else None,
            card_cache_path=Path(card_cache_raw) if card_cache_raw else None,
        )


def _resolve_deck(deck_name: str) -> str:
    candidate = Path(deck_name)
    if candidate.exists():
        return str(candidate)
    return str(_resolve_deck_path(deck_name))


def _build_opponent(opponent_type: str, seed: int) -> BaseAgent:
    if opponent_type == "random":
        return RandomAgent(seed=seed)
    if opponent_type == "charizard_heuristic":
        return CharizardHeuristicAgent(seed=seed)
    raise ValueError(
        f"Unsupported opponent type {opponent_type!r}. "
        "Supported: 'random', 'charizard_heuristic'."
    )


def _parse_side(side: str) -> PlayerId:
    normalized = side.strip().lower()
    if normalized in {"player1", "p1", "1"}:
        return PlayerId.PLAYER1
    if normalized in {"player2", "p2", "2"}:
        return PlayerId.PLAYER2
    raise ValueError(f"Unsupported agent_side {side!r}. Use 'player1' or 'player2'.")


class PTCGIndexedSession:
    """Thread-safe single-game PTCG referee session in indexed-action mode."""

    def __init__(self, config: GameSessionConfig) -> None:
        self.config = config
        self.agent_player_id = _parse_side(config.agent_side)
        self.opponent_player_id = (
            PlayerId.PLAYER2 if self.agent_player_id == PlayerId.PLAYER1 else PlayerId.PLAYER1
        )
        self._lock = threading.Lock()
        self._rng = random.Random(config.seed + 20261)
        self._observer = StateObserver()
        self._card_query = CardQueryTool(cache_path=config.card_cache_path)
        self._opponent = _build_opponent(config.opponent, seed=config.seed + 10007)
        self._opponent.reset()

        deck1_path = _resolve_deck(config.deck1)
        deck2_path = _resolve_deck(config.deck2)
        # Ensure global RNG inside ptcg-engine card effects is deterministic per seed.
        random.seed(config.seed)
        self._env = PokemonTCG(
            seed=config.seed,
            deck1=deck1_path,
            deck2=deck2_path,
            record_game=False,
        )

        self._started_at = time.time()
        self._finished_at: float | None = None
        self._total_steps = 0
        self._agent_decisions = 0
        self._opponent_steps = 0
        self._auto_steps = 0
        self._illegal_actions = 0
        self._termination_reason: str | None = None
        self._history: list[dict[str, Any]] = []
        self._last_executed_action: str | None = None
        self._last_auto_executed: list[str] = []
        self._last_opponent_actions: list[str] = []

        self._obs, _reward, self._done, self._info = self._env.reset()
        self._advance_to_agent_decision()
        self._persist_outcome()

    # ------------------------------------------------------------------
    # Public API (called by FastAPI REST + MCP endpoints)
    # ------------------------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return self._build_state_payload(
                ok=True,
                message=None,
                include_transition=True,
            )

    def act(self, action_id: int) -> dict[str, Any]:
        with self._lock:
            if self._is_game_over():
                return self._build_state_payload(
                    ok=False,
                    message="Game is already over. Do not call act again; you can finish now.",
                    include_transition=False,
                )

            available = self._current_available_actions()
            if not isinstance(action_id, int) or isinstance(action_id, bool):
                self._illegal_actions += 1
                self._append_log(
                    {
                        "event": "illegal_action",
                        "turn": self._turn_number(),
                        "step": self._total_steps,
                        "action_id": action_id,
                        "reason": "action_id must be an integer",
                    }
                )
                self._check_illegal_limit()
                self._persist_outcome()
                return self._build_state_payload(
                    ok=False,
                    message=f"Invalid action_id {action_id!r}: must be an integer in [0, {len(available) - 1}].",
                    include_transition=False,
                )

            if action_id < 0 or action_id >= len(available):
                self._illegal_actions += 1
                self._append_log(
                    {
                        "event": "illegal_action",
                        "turn": self._turn_number(),
                        "step": self._total_steps,
                        "action_id": action_id,
                        "reason": f"out of range [0, {len(available) - 1}]",
                    }
                )
                self._check_illegal_limit()
                self._persist_outcome()
                return self._build_state_payload(
                    ok=False,
                    message=f"Invalid action_id {action_id}: must be between 0 and {len(available) - 1}.",
                    include_transition=False,
                )

            action = available[action_id]
            action_nl = self._format_single_action(action, available)
            self._last_executed_action = action_nl
            self._last_auto_executed = []
            self._last_opponent_actions = []

            self._obs, _reward, self._done, self._info = self._env.step(action)
            self._total_steps += 1
            self._agent_decisions += 1
            entry = {
                "event": "agent_action",
                "turn": self._turn_number(),
                "step": self._total_steps,
                "action_id": action_id,
                "action": action_nl,
            }
            self._history.append(entry)
            self._append_log(entry)

            self._advance_to_agent_decision()
            self._persist_outcome()
            return self._build_state_payload(
                ok=True,
                message=None,
                include_transition=True,
            )

    def query_card(self, card_id: str) -> dict[str, Any]:
        with self._lock:
            normalized = card_id.strip()
            data = self._card_query.query(normalized)
            if data is None:
                return {
                    "ok": False,
                    "card_id": normalized,
                    "text": f"Card not found in offline cache: {normalized}",
                    "data": None,
                }
            formatted = self._card_query.format_result(data)
            return {
                "ok": True,
                "card_id": normalized,
                "text": formatted,
                "data": data,
            }

    def query_discard(self, player: str = "me") -> dict[str, Any]:
        with self._lock:
            target = player.strip().lower()
            if target not in {"me", "opponent"}:
                return {
                    "ok": False,
                    "player": target,
                    "cards": [],
                    "text": "Invalid player parameter. Use 'me' or 'opponent'.",
                }
            my_player, opp_player = self._get_agent_and_opponent_players()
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
            return {
                "ok": True,
                "player": target,
                "cards": cards,
                "text": text,
            }

    def get_history(self, last_n: int = 20) -> dict[str, Any]:
        with self._lock:
            limit = max(1, min(int(last_n), 200))
            items = self._history[-limit:]
            if not items:
                text = "No actions recorded yet."
            else:
                lines = [f"Recent actions (last {len(items)} of {len(self._history)}):"]
                for item in items:
                    actor = {
                        "agent_action": "YOU",
                        "auto_action": "YOU(auto)",
                        "opponent_action": "OPP",
                    }.get(item["event"], item["event"])
                    lines.append(
                        f"  [step {item['step']} | turn {item['turn']}] {actor}: {item['action']}"
                    )
                text = "\n".join(lines)
            return {
                "ok": True,
                "total_events": len(self._history),
                "events": items,
                "text": text,
            }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            outcome = self._compute_outcome()
            return {
                "ok": True,
                "game_over": outcome["finished"],
                "turn_number": self._turn_number(),
                "total_steps": self._total_steps,
                "agent_decisions": self._agent_decisions,
                "illegal_actions": self._illegal_actions,
                "agent_prizes_remaining": outcome["agent_prizes_remaining"],
                "opponent_prizes_remaining": outcome["opponent_prizes_remaining"],
                "result": outcome["result"],
                "termination_reason": outcome["termination_reason"],
            }

    def get_outcome(self) -> dict[str, Any]:
        with self._lock:
            return self._compute_outcome()

    # ------------------------------------------------------------------
    # Internal engine loop
    # ------------------------------------------------------------------

    def _is_game_over(self) -> bool:
        return bool(self._done or self._termination_reason is not None)

    def _current_available_actions(self) -> list[Any]:
        return list(self._info.get("raw_available_actions", []))

    def _turn_number(self) -> int:
        state = self._obs if hasattr(self._obs, "player1") else self._env.gamestate
        return int(getattr(state, "turn_number", 0))

    def _get_agent_and_opponent_players(self):
        state = self._obs if hasattr(self._obs, "player1") else self._env.gamestate
        if self.agent_player_id == PlayerId.PLAYER1:
            return state.player1, state.player2
        return state.player2, state.player1

    def _check_illegal_limit(self) -> None:
        if self._illegal_actions >= self.config.max_illegal_actions and not self._is_game_over():
            self._done = True
            self._termination_reason = "max_illegal_actions_exceeded"
            self._finished_at = time.time()

    def _advance_to_agent_decision(self) -> None:
        """Advance opponent turns, hidden prompts, and forced single actions."""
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

            turn = self._info.get("turn")
            if turn != self.agent_player_id:
                action = self._opponent.predict(self._obs, self._info)
                action_nl = action.to_nl()
                self._obs, _reward, self._done, self._info = self._env.step(action)
                self._total_steps += 1
                self._opponent_steps += 1
                self._last_opponent_actions.append(action_nl)
                entry = {
                    "event": "opponent_action",
                    "turn": self._turn_number(),
                    "step": self._total_steps,
                    "action": action_nl,
                }
                self._history.append(entry)
                self._append_log(entry)
                continue

            # Agent's turn: auto-resolve hidden card prompts (e.g. blind prize draw)
            prompt = self._info.get("prompt")
            if prompt and getattr(prompt, "hidden", False):
                action = self._rng.choice(available)
                action_nl = action.to_nl()
                self._obs, _reward, self._done, self._info = self._env.step(action)
                self._total_steps += 1
                self._auto_steps += 1
                self._last_auto_executed.append(f"[hidden pick] {action_nl}")
                entry = {
                    "event": "auto_action",
                    "turn": self._turn_number(),
                    "step": self._total_steps,
                    "action": f"[hidden pick] {action_nl}",
                }
                self._history.append(entry)
                self._append_log(entry)
                continue

            # Optional: auto-resolve single forced action
            if self.config.auto_single_action and len(available) == 1:
                action = available[0]
                action_nl = action.to_nl()
                self._obs, _reward, self._done, self._info = self._env.step(action)
                self._total_steps += 1
                self._auto_steps += 1
                self._last_auto_executed.append(f"[only legal action] {action_nl}")
                entry = {
                    "event": "auto_action",
                    "turn": self._turn_number(),
                    "step": self._total_steps,
                    "action": f"[only legal action] {action_nl}",
                }
                self._history.append(entry)
                self._append_log(entry)
                continue

            # Reached a genuine interactive decision for the agent.
            return

        if self._finished_at is None:
            self._finished_at = time.time()
        if self._termination_reason is None:
            self._termination_reason = "game_finished"

    # ------------------------------------------------------------------
    # Observation & rendering
    # ------------------------------------------------------------------

    def _format_single_action(self, action: Any, all_actions: list[Any]) -> str:
        formatted = self._observer._build_available_actions(all_actions)
        for candidate, text in zip(all_actions, formatted):
            if candidate is action:
                return text
        return action.to_nl()

    def _build_safe_observation(self) -> StateObservation:
        """Build a strictly single-perspective observation for the agent side."""
        state = self._obs if hasattr(self._obs, "player1") else self._env.gamestate
        my_player, opp_player = self._get_agent_and_opponent_players()
        available = [] if self._is_game_over() else self._current_available_actions()
        available_nl = self._observer._build_available_actions(available)
        return StateObservation(
            turn=state.turn.name.lower() if getattr(state, "turn", None) else "none",
            turn_number=int(getattr(state, "turn_number", 0)),
            timestep=int(getattr(state, "timestep", 0)),
            my=self._observer._build_player_obs(my_player, reveal_hand=True),
            opponent=self._observer._build_player_obs(opp_player, reveal_hand=False),
            stadium=state.stadium[0].name if getattr(state, "stadium", None) else None,
            choosing_card=bool(self._info.get("is_choosing_card", False))
            and not self._is_game_over(),
            choosing_tips=(
                "" if self._is_game_over() else self._observer._get_choosing_tips(self._info)
            ),
            opponent_last_turn_actions=list(self._last_opponent_actions),
            available_actions=available_nl,
        )

    def _build_state_payload(
        self,
        *,
        ok: bool,
        message: str | None,
        include_transition: bool,
    ) -> dict[str, Any]:
        obs = self._build_safe_observation()
        indexed_actions = [
            {"id": idx, "description": desc} for idx, desc in enumerate(obs.available_actions)
        ]
        outcome = self._compute_outcome()
        game_over = outcome["finished"]

        payload: dict[str, Any] = {
            "ok": ok,
            "message": message,
            "game_over": game_over,
            "agent_side": self.agent_player_id.name.lower(),
            "turn_number": obs.turn_number,
            "total_steps": self._total_steps,
            "agent_decisions": self._agent_decisions,
            "executed_action": self._last_executed_action if include_transition else None,
            "auto_executed": list(self._last_auto_executed) if include_transition else [],
            "opponent_actions": list(self._last_opponent_actions) if include_transition else [],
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
        payload["rendered"] = self._render_compact_text(payload, obs)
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

    def _render_compact_text(self, payload: dict[str, Any], obs: StateObservation) -> str:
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
            f"Turn {obs.turn_number} | Side: {self.agent_player_id.name} | "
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
    # Outcome & persistence
    # ------------------------------------------------------------------

    def _compute_outcome(self) -> dict[str, Any]:
        my_player, opp_player = self._get_agent_and_opponent_players()
        my_prizes = len(my_player.prize)
        opp_prizes = len(opp_player.prize)
        prizes_taken = 6 - my_prizes
        opp_prizes_taken = 6 - opp_prizes
        prize_diff = opp_prizes - my_prizes  # positive => agent took more prizes

        finished = self._is_game_over()
        winner = self._info.get("winner") or getattr(self._env, "winner", None)
        winner_side: str | None = None
        if winner == PlayerId.PLAYER1:
            winner_side = "player1"
        elif winner == PlayerId.PLAYER2:
            winner_side = "player2"

        if not finished:
            result = "in_progress"
            win_score = 0.0
        elif self._termination_reason == "max_illegal_actions_exceeded":
            result = "loss"
            win_score = 0.0
        elif winner == self.agent_player_id:
            result = "win"
            win_score = 1.0
        elif winner == self.opponent_player_id:
            result = "loss"
            win_score = 0.0
        else:
            result = "draw"
            win_score = 0.5

        total_attempts = self._agent_decisions + self._illegal_actions
        legal_rate = (self._agent_decisions / total_attempts) if total_attempts > 0 else 1.0
        duration = (self._finished_at or time.time()) - self._started_at

        return {
            "finished": finished,
            "result": result,
            "win": win_score,
            "winner_side": winner_side,
            "agent_side": self.agent_player_id.name.lower(),
            "deck1": self.config.deck1,
            "deck2": self.config.deck2,
            "opponent": self.config.opponent,
            "seed": self.config.seed,
            "agent_prizes_remaining": my_prizes,
            "opponent_prizes_remaining": opp_prizes,
            "prizes_taken": prizes_taken,
            "opponent_prizes_taken": opp_prizes_taken,
            "prize_diff": prize_diff,
            "total_steps": self._total_steps,
            "agent_decisions": self._agent_decisions,
            "opponent_steps": self._opponent_steps,
            "auto_steps": self._auto_steps,
            "illegal_actions": self._illegal_actions,
            "legal_action_rate": round(legal_rate, 4),
            "turn_number": self._turn_number(),
            "termination_reason": self._termination_reason,
            "duration_sec": round(duration, 3),
        }

    def _persist_outcome(self) -> None:
        if self.config.outcome_path is None:
            return
        self.config.outcome_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.config.outcome_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(self._compute_outcome(), indent=2), encoding="utf-8")
        tmp_path.replace(self.config.outcome_path)

    def _append_log(self, event: dict[str, Any]) -> None:
        if self.config.action_log_path is None:
            return
        self.config.action_log_path.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": round(time.time(), 3), **event}
        with open(self.config.action_log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

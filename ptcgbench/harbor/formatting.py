"""Unified observation, action disambiguation, card lookup, and decklist formatting
for PTCG Harbor sessions (shared by single-agent Referee and Two-Seat Arena).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ptcg.core.action import (
    AttachEnergyAction,
    AttackAction,
    ChooseCardAction,
    EvolvePokemonAction,
    RetreatAction,
    UseToolAction,
)
from ptcg.core.card import EnergyCard, PokemonCard, ToolCard
from ptcg.core.enums import CardPosition, PlayerId, Stage
from ptcg.core.player import Player

from ptcgbench.agents.tools.card_query import CardQueryTool, normalize_card_id

_DECK_LINE_RE = re.compile(r"^(\d+)\s+(.+?)\s+([A-Za-z0-9]+)\s+(\d+)\s*$")


def build_deck_info(deck_path: str | Path, card_query: CardQueryTool) -> dict[str, Any]:
    """Parse a starting 60-card decklist file into structured entries + readable text."""
    path = Path(deck_path)
    raw_lines = path.read_text(encoding="utf-8").splitlines()
    entries: list[dict[str, Any]] = []
    card_ids: set[str] = set()
    formatted_lines: list[str] = [f"Starting Decklist ({path.stem}):"]
    current_section = ""

    for raw in raw_lines:
        line = raw.strip()
        if not line:
            continue
        if line.endswith(":") or re.match(r"^(Pokémon|Pokemon|Trainer|Energy):\s*\d+", line):
            current_section = line
            formatted_lines.append(f"\n{line}")
            continue
        match = _DECK_LINE_RE.match(line)
        if match:
            count = int(match.group(1))
            name = match.group(2).strip()
            cid = normalize_card_id(f"{match.group(3)}-{match.group(4)}")
            card_ids.add(cid)
            cached = card_query.query(cid)
            display_name = cached.get("name", name) if cached else name
            entries.append(
                {
                    "section": current_section,
                    "count": count,
                    "name": display_name,
                    "id": cid,
                }
            )
            formatted_lines.append(f"  {count}x {display_name} ({cid})")
        else:
            formatted_lines.append(f"  {line}")

    return {
        "ok": True,
        "deck_name": path.stem,
        "total_cards": sum(e["count"] for e in entries),
        "entries": entries,
        "card_ids": sorted(card_ids),
        "text": "\n".join(formatted_lines),
    }


def query_card_payload(
    card_query: CardQueryTool,
    query_str: str,
    *,
    preferred_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Flexible card lookup supporting exact ID, unpadded ID, exact name, and partial name."""
    raw = query_str.strip()
    matches = card_query.query_many(raw, preferred_ids=preferred_ids)
    if not matches:
        return {
            "ok": False,
            "query": raw,
            "card_id": raw,
            "text": (
                f"Card not found for query {raw!r}. "
                "Tip: pass a card ID (e.g. PAF-054, OBF-080) or a card name "
                "(e.g. 'Charizard ex', 'Cleffa', 'Manaphy'), or run `ptcg deck` to see all IDs in your deck."
            ),
            "data": None,
        }

    # Show up to 3 best matches cleanly when searching by name.
    shown = matches[:3]
    blocks = [card_query.format_result(data, card_id=cid) for cid, data in shown]
    if len(matches) > 3:
        extra = ", ".join(f"{data.get('name')} ({cid})" for cid, data in matches[3:10])
        blocks.append(f"... and {len(matches) - 3} more matches: {extra}")

    primary_id, primary_data = shown[0]
    return {
        "ok": True,
        "query": raw,
        "card_id": primary_id,
        "matched_ids": [cid for cid, _ in matches],
        "text": "\n\n---\n\n".join(blocks),
        "data": primary_data,
    }


def _card_max_hp(card: PokemonCard, card_query: CardQueryTool) -> int:
    cached = card_query.query(getattr(card, "id", ""))
    if cached and isinstance(cached.get("hp"), int):
        return max(cached["hp"], int(getattr(card, "hp", 0)))
    return int(getattr(card, "hp", 0))


def _zone_slot_label(card: Any) -> str | None:
    pos = getattr(card, "cardPosition", None)
    if pos == CardPosition.ACTIVE:
        return "Active"
    if pos == CardPosition.BENCH:
        idx = getattr(card, "index", None)
        return f"Bench #{idx}" if idx is not None else "Bench"
    return None


def _short_field_pokemon_desc(card: Any, card_query: CardQueryTool) -> str:
    slot = _zone_slot_label(card)
    parts: list[str] = []
    if slot:
        parts.append(slot)
    if isinstance(card, PokemonCard):
        hp = int(getattr(card, "hp", 0))
        max_hp = _card_max_hp(card, card_query)
        parts.append(f"HP={hp}/{max_hp}")
        energy = [e.name for e in getattr(card, "energy", [])]
        if energy:
            parts.append(f"Energy=[{', '.join(energy)}]")
    return f"[{card.name} ({', '.join(parts)})]" if parts else f"[{card.name}]"


def _format_choice_card(card: Any, card_query: CardQueryTool) -> str:
    pos = getattr(card, "cardPosition", None)
    if pos in (CardPosition.ACTIVE, CardPosition.BENCH):
        return _short_field_pokemon_desc(card, card_query)
    cid = getattr(card, "id", "")
    return f"[{card.name} ({cid})]" if cid else f"[{card.name}]"


def format_action(action: Any, card_query: CardQueryTool) -> str:
    """Format a legal Action unambiguously with zone/slot labels and card IDs."""
    if isinstance(action, ChooseCardAction):
        if action.hidden:
            plural = "cards" if len(action.chosen) > 1 else "card"
            return f"{action._player_str()} chose {len(action.chosen)} hidden {plural}"
        if not action.chosen:
            return f"{action._player_str()} chose no cards (select 0)"
        card_str = ", ".join(_format_choice_card(c, card_query) for c in action.chosen)
        plural = "cards" if len(action.chosen) > 1 else "card"
        return f"{action._player_str()} chose {plural}: {card_str}"

    if isinstance(action, EvolvePokemonAction):
        target_desc = _short_field_pokemon_desc(action.target, card_query)
        src_id = getattr(action.source, "id", "")
        src_str = f"[{action.source.name} ({src_id})]" if src_id else f"[{action.source.name}]"
        return f"{action._player_str()} evolved {target_desc} into {src_str}"

    if isinstance(action, AttachEnergyAction):
        target_desc = _short_field_pokemon_desc(action.target, card_query)
        return f"{action._player_str()} attached [{action.source.name}] to {target_desc}"

    if isinstance(action, UseToolAction):
        target_desc = _short_field_pokemon_desc(action.target, card_query)
        return f"{action._player_str()} attached tool [{action.source.name}] to {target_desc}"

    if isinstance(action, RetreatAction):
        active_poke = getattr(action, "active_pokemon", None)
        if active_poke is not None:
            retreat_cost = len(getattr(active_poke, "retreat", []) or [])
            return f"{action._player_str()} retreated [{active_poke.name} (Active, retreat cost={retreat_cost})]"
        return action.to_nl()

    if isinstance(action, AttackAction):
        base_nl = action.to_nl()
        # Note when an attack has dynamic damage modifiers (e.g. '+' or 'x' in card cache).
        cached = card_query.query(getattr(action.source, "id", ""))
        if cached:
            atk_name = getattr(action.attack, "name", "")
            for atk in cached.get("attacks") or []:
                if atk.get("name") == atk_name:
                    dmg_info = atk.get("damage") or {}
                    suffix = dmg_info.get("suffix", "") if isinstance(dmg_info, dict) else ""
                    base_amt = dmg_info.get("amount") if isinstance(dmg_info, dict) else None
                    cur_dmg = getattr(action.attack, "damage", None)
                    if suffix and base_amt is not None and cur_dmg == base_amt:
                        return f"{base_nl} (base; {base_amt}{suffix} with effects)"
        return base_nl

    return action.to_nl()


def build_compact_pokemon(
    card: PokemonCard,
    slot_label: str,
    card_query: CardQueryTool,
) -> dict[str, Any]:
    hp = int(getattr(card, "hp", 0))
    max_hp = _card_max_hp(card, card_query)
    energy = [e.name for e in getattr(card, "energy", [])]
    attachments = getattr(card, "attachment", []) or []
    tools = [c.name for c in attachments if isinstance(c, ToolCard)]
    special_energies = [
        c.name
        for c in attachments
        if isinstance(c, EnergyCard) and getattr(c, "set_name", "") != "SVE"
    ]
    retreat_cost = len(getattr(card, "retreat", []) or [])
    weakness = [w.name for w in (getattr(card, "weakness", []) or []) if hasattr(w, "name")]
    prize = int(getattr(card, "prize", 1))
    damage_counters = int(getattr(card, "damage_counters", 0))
    played_this_turn = bool(
        getattr(card, "firstTurnPlayed", False)
        and getattr(card, "stage", None) == Stage.BASIC
    )

    item: dict[str, Any] = {
        "slot": slot_label,
        "name": card.name,
        "id": card.id,
        "hp": hp,
        "max_hp": max_hp,
        "energy": energy,
        "retreat_cost": retreat_cost,
        "prize": prize,
    }
    if damage_counters:
        item["damage_counters"] = damage_counters
    if tools:
        item["tools"] = tools
    if special_energies:
        item["special_energies"] = special_energies
    if weakness:
        item["weakness"] = weakness
    if played_this_turn:
        item["played_this_turn"] = True
    return item


def build_compact_player(
    player: Player,
    *,
    include_hand: bool,
    card_query: CardQueryTool,
) -> dict[str, Any]:
    active = [build_compact_pokemon(p, "Active", card_query) for p in player.active]
    bench = [
        build_compact_pokemon(p, f"Bench #{getattr(p, 'index', i + 1)}", card_query)
        for i, p in enumerate(player.bench)
    ]
    data: dict[str, Any] = {
        "active": active,
        "bench": bench,
        "hand_count": len(player.hand),
        "deck_count": len(player.left),
        "prize_count": len(player.prize),
        "discard_count": len(player.discard),
        "energy_played": bool(player.energyPlayedTurn),
        "supporter_played": bool(player.supporterPlayedTurn),
        "retreated": bool(player.retreatTurn),
    }
    if include_hand:
        data["hand"] = [{"name": c.name, "id": c.id} for c in player.hand]
    return data


def _fmt_board_pokemon(p: dict[str, Any]) -> str:
    parts = [f"[{p['slot']}] {p['name']} ({p['id']}) HP={p['hp']}/{p['max_hp']}"]
    if p.get("played_this_turn"):
        parts.append("[no-evolve]")
    if p.get("energy"):
        parts.append(f"Energy=[{', '.join(p['energy'])}]")
    if p.get("special_energies"):
        parts.append(f"SpecialEnergy=[{', '.join(p['special_energies'])}]")
    if p.get("tools"):
        parts.append(f"Tools=[{', '.join(p['tools'])}]")
    parts.append(f"Retreat={p['retreat_cost']}")
    if p.get("weakness"):
        parts.append(f"Weak=[{', '.join(p['weakness'])}]")
    if p.get("prize", 1) > 1:
        parts.append(f"{p['prize']}-Prize")
    return " ".join(parts)


def render_board_text(
    *,
    side: PlayerId,
    payload: dict[str, Any],
) -> str:
    """Render a crisp, unambiguous, low-token text summary of the game state."""
    lines: list[str] = []

    if payload.get("message"):
        prefix = "ERROR: " if not payload.get("ok", True) else "INFO: "
        lines.append(f"{prefix}{payload['message']}")

    if payload.get("executed_action"):
        lines.append(f"Executed: {payload['executed_action']}")
    if payload.get("auto_executed"):
        lines.append("Auto-executed:")
        for item in payload["auto_executed"]:
            lines.append(f"  - {item}")
    if payload.get("opponent_actions"):
        opp_acts = payload["opponent_actions"]
        lines.append(f"Opponent actions ({len(opp_acts)}):")
        for item in opp_acts[-12:]:
            lines.append(f"  - {item}")
        if len(opp_acts) > 12:
            lines.append(
                f"  ... ({len(opp_acts) - 12} earlier opponent actions omitted; use `ptcg history`)"
            )

    state = payload["state"]
    my = state["my"]
    opp = state["opponent"]
    turn_num = int(payload.get("turn_number", 0))
    choosing_card = bool(payload.get("choosing_card"))
    choosing_tips = payload.get("choosing_tips") or ""
    is_setup = choosing_card and ("game start" in choosing_tips.lower())

    my_prizes = int(my["prize_count"])
    opp_prizes = int(opp["prize_count"])
    my_taken = 6 - my_prizes
    opp_taken = 6 - opp_prizes

    turn_label = f"Turn {turn_num}"
    if is_setup:
        turn_label += " (SETUP)"
    elif turn_num == 0:
        turn_label += " (First turn of game: no Supporter / no Attack)"

    lines.append(
        f"{turn_label} | Side: {side.name} | "
        f"Prizes: You {my_prizes} left ({my_taken} taken) vs Opp {opp_prizes} left ({opp_taken} taken) | "
        f"Deck: You {my['deck_count']} vs Opp {opp['deck_count']} | "
        f"Discard: You {my['discard_count']} vs Opp {opp['discard_count']} | "
        f"Stadium: {state.get('stadium') or 'None'}"
    )

    if not is_setup:
        flags: list[str] = []
        if my.get("energy_played"):
            flags.append("energy_attached")
        # On turn 0 the engine sets supporterPlayedTurn=True as a rule restriction, not a played Supporter.
        if my.get("supporter_played") and turn_num > 0:
            flags.append("supporter_used")
        if my.get("retreated"):
            flags.append("retreated")
        if flags:
            lines.append(f"Turn flags: {', '.join(flags)}")

    your_active = ", ".join(_fmt_board_pokemon(p) for p in my["active"]) if my["active"] else "Empty"
    your_bench = ", ".join(_fmt_board_pokemon(p) for p in my["bench"]) if my["bench"] else "Empty"
    your_hand = (
        ", ".join(f"{c['name']} ({c['id']})" for c in my.get("hand", []))
        if my.get("hand")
        else "Empty"
    )
    opp_active = ", ".join(_fmt_board_pokemon(p) for p in opp["active"]) if opp["active"] else "Empty"
    opp_bench = ", ".join(_fmt_board_pokemon(p) for p in opp["bench"]) if opp["bench"] else "Empty"

    lines.append(f"Your Active: {your_active}")
    lines.append(f"Your Bench ({len(my['bench'])}): {your_bench}")
    lines.append(f"Your Hand ({my['hand_count']}): {your_hand}")
    lines.append(f"Opp Active: {opp_active}")
    lines.append(f"Opp Bench ({len(opp['bench'])}): {opp_bench}")
    lines.append(f"Opp Hand: {opp['hand_count']} cards (hidden)")

    if payload.get("game_over"):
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

    if choosing_card:
        lines.append(f"CARD SELECTION PROMPT: {choosing_tips}")

    actions = payload.get("available_actions") or []
    lines.append(f"Available Actions ({len(actions)}):")
    for act in actions:
        lines.append(f"  [{act['id']}] {act['description']}")

    return "\n".join(lines)

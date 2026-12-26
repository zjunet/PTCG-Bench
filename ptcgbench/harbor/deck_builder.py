"""Standard 60-card deck-building pool discovery, parsing, and validation for Harbor.

Enforces official Pokemon TCG Standard 60-card deck construction rules against
the live `ptcg-engine` card registry so agents in both Single-Agent Mode and
Two-Seat Arena Mode can browse playable cards, inspect card text, and submit
custom 60-card decks before the match starts.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from ptcg.core.card import EnergyCard, PokemonCard
from ptcg.core.card_registry import registry
from ptcg.core.enums import CardType, EnergyType, Stage, TrainerType
from ptcg.utils.load_deck import load_deck

from ptcgbench.agents.tools.card_query import CardQueryTool, normalize_card_id

STANDARD_DECK_SIZE = 60
STANDARD_MAX_COPIES = 4
CUSTOM_DECK_SENTINELS = frozenset({"custom", "build", "deck_build", "deck-build"})

# Known ACE SPEC cards in the ptcg-engine registry. Also checked dynamically via cache tags.
ACE_SPEC_CARD_IDS = frozenset(
    {
        "TEF-153",  # Master Ball
        "TEF-157",  # Prime Catcher
        "TWM-152",  # Hyper Aroma
        "TWM-163",  # Secret Box
    }
)

_CARD_TYPE_LABELS: dict[CardType, str] = {
    CardType.GRASS: "Grass",
    CardType.FIRE: "Fire",
    CardType.WATER: "Water",
    CardType.LIGHTNING: "Lightning",
    CardType.PSYCHIC: "Psychic",
    CardType.FIGHTING: "Fighting",
    CardType.DARK: "Darkness",
    CardType.METAL: "Metal",
    CardType.DRAGON: "Dragon",
    CardType.COLORLESS: "Colorless",
}

_STAGE_LABELS: dict[Stage, str] = {
    Stage.BASIC: "Basic",
    Stage.STAGE_1: "Stage1",
    Stage.STAGE_2: "Stage2",
}

_TRAINER_LABELS: dict[TrainerType, str] = {
    TrainerType.ITEM: "Item",
    TrainerType.SUPPORTER: "Supporter",
    TrainerType.STADIUM: "Stadium",
    TrainerType.TOOL: "Tool",
}

_SECTION_HEADER_RE = re.compile(
    r"^(?:pok[eé]mon|trainer|energy|total\s+cards?)\s*:\s*\d*\s*$",
    re.IGNORECASE,
)
# Matches: "4 PAF-007", "4x PAF-007", "4x Charmander (PAF-007)", "4 Charmander PAF-007"
_HYPHEN_ID_LINE_RE = re.compile(
    r"^(\d+)\s*[xX]?\s+(?:.+?\s+)?\(?([A-Za-z0-9]+)-(\d+)\)?\s*$"
)
# Matches standard PTCGL format: "4 Charmander PAF 007" or "4 PAF 7"
_SPACE_ID_LINE_RE = re.compile(
    r"^(\d+)\s*[xX]?\s+(?:.+?\s+)?([A-Za-z][A-Za-z0-9]{1,5})\s+(\d{1,4})\s*$"
)


def is_deck_build_spec(deck_name: str | None) -> bool:
    """Return True if a deck specifier denotes interactive custom deck construction."""
    if not deck_name:
        return False
    return deck_name.strip().lower() in CUSTOM_DECK_SENTINELS


def _is_basic_energy(card: Any) -> bool:
    return isinstance(card, EnergyCard) and getattr(card, "energyType", None) == EnergyType.BASIC


def _is_basic_pokemon(card: Any) -> bool:
    return isinstance(card, PokemonCard) and getattr(card, "stage", None) == Stage.BASIC


def _is_radiant_pokemon(card: Any, cached: dict[str, Any] | None = None) -> bool:
    if not isinstance(card, PokemonCard):
        return False
    if (card.name or "").startswith("Radiant "):
        return True
    if cached and any(str(t).lower() == "radiant" for t in (cached.get("tags") or [])):
        return True
    return False


def _is_ace_spec(card_id: str, card: Any, cached: dict[str, Any] | None = None) -> bool:
    if card_id in ACE_SPEC_CARD_IDS:
        return True
    if cached:
        if any(str(t).lower() == "ace spec" for t in (cached.get("tags") or [])):
            return True
        if "ace spec" in str(cached.get("rule_box") or "").lower():
            return True
    if "ace spec" in str(getattr(card, "text", "") or "").lower():
        return True
    return False


def _canonical_card_record(
    card_id: str, card_query: CardQueryTool | None = None
) -> dict[str, Any]:
    """Build a normalized pool entry for one engine-registered card ID."""
    cls = registry.get(card_id)
    if cls is None:
        raise KeyError(f"Card {card_id!r} is not registered in ptcg-engine.")
    card = cls()
    cached = card_query.query(card_id) if card_query is not None else None

    basic_energy = _is_basic_energy(card)
    basic_pokemon = _is_basic_pokemon(card)
    radiant = _is_radiant_pokemon(card, cached)
    ace_spec = _is_ace_spec(card_id, card, cached)

    tags: list[str] = []
    if radiant:
        tags.append("Radiant")
    if ace_spec:
        tags.append("ACE SPEC")
    if basic_energy:
        tags.append("Unlimited")

    if isinstance(card, PokemonCard):
        category = "pokemon"
        subtype = _STAGE_LABELS.get(getattr(card, "stage", None), "Basic")
        ptype = _CARD_TYPE_LABELS.get(getattr(card, "cardType", None), "")
        evolve_from_raw = getattr(card, "evolveFrom", None)
        if isinstance(evolve_from_raw, list):
            evolve_from = ", ".join(str(x) for x in evolve_from_raw if x)
        elif isinstance(evolve_from_raw, str):
            evolve_from = evolve_from_raw
        else:
            evolve_from = (cached or {}).get("evolve_from") or ""
        hp = int(getattr(card, "hp", 0))
        prize = int(getattr(card, "prize", 1))
        retreat = len(getattr(card, "retreat", []) or [])
        ability_names: list[str] = []
        ab = getattr(card, "ability", None)
        if ab:
            for item in (ab if isinstance(ab, list) else [ab]):
                aname = getattr(item, "name", None)
                if aname:
                    ability_names.append(str(aname))
        attack_names = [
            str(atk.name) for atk in (getattr(card, "attacks", []) or []) if getattr(atk, "name", None)
        ]
        max_copies: int | None = 1 if radiant else STANDARD_MAX_COPIES
        return {
            "id": card_id,
            "name": card.name,
            "category": category,
            "subtype": subtype,
            "hp": hp,
            "type": ptype,
            "evolve_from": evolve_from or None,
            "prize": prize,
            "retreat": retreat,
            "abilities": ability_names,
            "attacks": attack_names,
            "is_basic_pokemon": basic_pokemon,
            "is_basic_energy": False,
            "is_radiant": radiant,
            "is_ace_spec": False,
            "max_copies": max_copies,
            "tags": tags,
        }

    if isinstance(card, EnergyCard):
        category = "energy"
        subtype = "Basic Energy" if basic_energy else "Special Energy"
        max_copies = None if basic_energy else (1 if ace_spec else STANDARD_MAX_COPIES)
        effect = (cached or {}).get("effect") or getattr(card, "text", "") or ""
        return {
            "id": card_id,
            "name": card.name,
            "category": category,
            "subtype": subtype,
            "effect": effect,
            "is_basic_pokemon": False,
            "is_basic_energy": basic_energy,
            "is_radiant": False,
            "is_ace_spec": ace_spec,
            "max_copies": max_copies,
            "tags": tags,
        }

    # TrainerCard
    category = "trainer"
    subtype = _TRAINER_LABELS.get(getattr(card, "trainerType", None), "Item")
    max_copies = 1 if ace_spec else STANDARD_MAX_COPIES
    effect = (cached or {}).get("effect") or getattr(card, "text", "") or ""
    return {
        "id": card_id,
        "name": card.name,
        "category": category,
        "subtype": subtype,
        "effect": effect,
        "is_basic_pokemon": False,
        "is_basic_energy": False,
        "is_radiant": False,
        "is_ace_spec": ace_spec,
        "max_copies": max_copies,
        "tags": tags,
    }


def _normalize_subtype_filter(raw: str) -> str:
    return re.sub(r"[\s_-]+", "", raw.strip().lower())


def get_card_pool(
    card_query: CardQueryTool | None = None,
    *,
    category: str = "all",
    subtype: str = "",
    search: str = "",
    allowed_card_ids: set[str] | None = None,
) -> dict[str, Any]:
    """List playable cards from the ptcg-engine registry with optional filters."""
    cat_norm = (category or "all").strip().lower()
    if cat_norm in {"pokémon", "poke"}:
        cat_norm = "pokemon"
    if cat_norm not in {"all", "pokemon", "trainer", "energy"}:
        return {
            "ok": False,
            "total_pool_cards": len(registry.list_all()),
            "count": 0,
            "cards": [],
            "text": (
                f"Invalid category {category!r}. Use 'all', 'pokemon', 'trainer', or 'energy'."
            ),
        }

    sub_norm = _normalize_subtype_filter(subtype or "")
    search_norm = (search or "").strip().lower()

    all_ids = sorted(registry.list_all())
    if allowed_card_ids is not None:
        all_ids = [cid for cid in all_ids if cid in allowed_card_ids]

    records = [_canonical_card_record(cid, card_query) for cid in all_ids]
    filtered: list[dict[str, Any]] = []
    for rec in records:
        if cat_norm != "all" and rec["category"] != cat_norm:
            continue
        if sub_norm and _normalize_subtype_filter(rec["subtype"]) != sub_norm:
            continue
        if search_norm:
            haystack_parts = [
                rec["id"],
                rec["name"],
                rec["subtype"],
                rec.get("type") or "",
                rec.get("evolve_from") or "",
                rec.get("effect") or "",
                " ".join(rec.get("abilities") or []),
                " ".join(rec.get("attacks") or []),
                " ".join(rec.get("tags") or []),
            ]
            if search_norm not in " ".join(haystack_parts).lower():
                continue
        filtered.append(rec)

    cat_order = {"pokemon": 0, "trainer": 1, "energy": 2}
    sub_order = {
        "Basic": 0,
        "Stage1": 1,
        "Stage2": 2,
        "Supporter": 0,
        "Item": 1,
        "Tool": 2,
        "Stadium": 3,
        "Basic Energy": 0,
        "Special Energy": 1,
    }
    filtered.sort(
        key=lambda r: (
            cat_order.get(r["category"], 9),
            sub_order.get(r["subtype"], 9),
            r["name"].lower(),
            r["id"],
        )
    )

    lines: list[str] = [
        f"Playable Card Pool ({len(filtered)} of {len(records)} cards shown"
        + (f", filter: category={cat_norm}" if cat_norm != "all" else "")
        + (f", subtype={subtype}" if subtype else "")
        + (f", search={search!r}" if search else "")
        + ")",
        "Standard 60-card rules: exact 60 cards | >=1 Basic Pokemon | <=4 copies per card name (Basic Energy unlimited) | <=1 Radiant Pokemon total | <=1 ACE SPEC total.",
    ]

    if not filtered:
        lines.append("No cards matched your filter.")
    else:
        current_group: tuple[str, str] | None = None
        for rec in filtered:
            group = (rec["category"], rec["subtype"])
            if group != current_group:
                current_group = group
                header_cat = rec["category"].capitalize()
                lines.append(f"\n[{header_cat} — {rec['subtype']}]")

            tag_str = f" [{', '.join(rec['tags'])}]" if rec["tags"] else ""
            if rec["category"] == "pokemon":
                parts = [f"HP={rec['hp']}"]
                if rec.get("type"):
                    parts.append(rec["type"])
                if rec.get("evolve_from"):
                    parts.append(f"from {rec['evolve_from']}")
                if rec.get("prize", 1) > 1:
                    parts.append(f"{rec['prize']}-Prize")
                if rec.get("abilities"):
                    parts.append(f"Ability: {', '.join(rec['abilities'])}")
                lines.append(
                    f"  {rec['id']:8s} | {rec['name']} ({', '.join(parts)}){tag_str}"
                )
            else:
                eff = (rec.get("effect") or "").strip().replace("\n", " ")
                if len(eff) > 95:
                    eff = eff[:92].rstrip() + "..."
                eff_str = f" — {eff}" if eff else ""
                lines.append(f"  {rec['id']:8s} | {rec['name']}{tag_str}{eff_str}")

    lines.append("\nTip: Use `ptcg card <id_or_name>` for full card text, attacks, and retreat cost.")

    return {
        "ok": True,
        "total_pool_cards": len(records),
        "count": len(filtered),
        "cards": filtered,
        "text": "\n".join(lines),
    }


def _parse_int_count(raw: Any, context: str, errors: list[str]) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int):
        try:
            val = int(str(raw).strip())
        except (TypeError, ValueError):
            errors.append(f"{context}: invalid count {raw!r} (must be a positive integer).")
            return None
    else:
        val = raw
    if val <= 0:
        errors.append(f"{context}: count must be a positive integer (got {val}).")
        return None
    return val


def parse_deck_submission(deck_input: Any) -> tuple[dict[str, int], list[str]]:
    """Parse flexible deck submission formats into `{normalized_card_id: count}`."""
    counts: dict[str, int] = {}
    errors: list[str] = []

    if deck_input is None:
        return counts, ["Deck payload is empty."]

    # If a JSON-encoded string was passed, decode it first.
    if isinstance(deck_input, str):
        stripped = deck_input.strip()
        if not stripped:
            return counts, ["Deck text is empty."]
        if stripped[0] in {"[", "{"}:
            try:
                decoded = json.loads(stripped)
            except json.JSONDecodeError:
                decoded = None
            if isinstance(decoded, (list, dict)):
                deck_input = decoded

    if isinstance(deck_input, dict):
        # Support wrapper {"cards": [...]} or {"deck": ...}
        if "cards" in deck_input and len(deck_input) == 1:
            return parse_deck_submission(deck_input["cards"])
        if "entries" in deck_input and len(deck_input) == 1:
            return parse_deck_submission(deck_input["entries"])
        for raw_cid, raw_count in deck_input.items():
            cid = normalize_card_id(str(raw_cid))
            cnt = _parse_int_count(raw_count, f"Card {raw_cid!r}", errors)
            if cnt is not None:
                counts[cid] = counts.get(cid, 0) + cnt
        return counts, errors

    if isinstance(deck_input, list):
        if not deck_input:
            return counts, ["Deck list is empty."]
        if all(isinstance(item, str) for item in deck_input):
            deck_input = "\n".join(deck_input)
        else:
            for idx, item in enumerate(deck_input, 1):
                if isinstance(item, str):
                    sub_counts, sub_errors = parse_deck_submission(item)
                    errors.extend(sub_errors)
                    for cid, cnt in sub_counts.items():
                        counts[cid] = counts.get(cid, 0) + cnt
                    continue
                if not isinstance(item, dict):
                    errors.append(
                        f"Entry #{idx}: expected object {{'card_id': 'PAF-007', 'count': 4}} or text line."
                    )
                    continue
                raw_cid = item.get("card_id") or item.get("id")
                if not raw_cid:
                    errors.append(f"Entry #{idx}: missing 'card_id'.")
                    continue
                raw_cnt = item.get("count", item.get("qty", item.get("quantity")))
                cid = normalize_card_id(str(raw_cid))
                cnt = _parse_int_count(raw_cnt, f"Entry #{idx} ({cid})", errors)
                if cnt is not None:
                    counts[cid] = counts.get(cid, 0) + cnt
            return counts, errors

    if not isinstance(deck_input, str):
        return counts, [
            "Unsupported deck format. Provide decklist text, a JSON list of {card_id, count}, or {card_id: count}."
        ]

    for lineno, raw_line in enumerate(deck_input.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if _SECTION_HEADER_RE.match(line):
            continue
        # Also ignore bare section headers ending in ':' (e.g. "Pokemon:")
        if line.endswith(":") and not line[0].isdigit():
            continue

        m = _HYPHEN_ID_LINE_RE.match(line)
        if m:
            cnt = _parse_int_count(m.group(1), f"Line {lineno}", errors)
            cid = normalize_card_id(f"{m.group(2)}-{m.group(3)}")
            if cnt is not None:
                counts[cid] = counts.get(cid, 0) + cnt
            continue

        m = _SPACE_ID_LINE_RE.match(line)
        if m:
            cnt = _parse_int_count(m.group(1), f"Line {lineno}", errors)
            cid = normalize_card_id(f"{m.group(2)}-{m.group(3)}")
            if cnt is not None:
                counts[cid] = counts.get(cid, 0) + cnt
            continue

        errors.append(
            f"Line {lineno}: cannot parse {line!r}. "
            "Expected format like '4 Charmander PAF 007' or '4 PAF-007'."
        )

    if not counts and not errors:
        errors.append("Deck contains no card entries.")

    return counts, errors


def build_deck_info_from_lines(
    deck_lines: list[str],
    card_query: CardQueryTool,
    *,
    deck_name: str = "custom",
) -> dict[str, Any]:
    """Build the same structured deck_info payload as `formatting.build_deck_info` from lines."""
    entries: list[dict[str, Any]] = []
    card_ids: set[str] = set()
    by_section: dict[str, list[dict[str, Any]]] = {
        "Pokémon": [],
        "Trainer": [],
        "Energy": [],
    }

    counts, _ = parse_deck_submission(deck_lines)
    for cid in sorted(counts):
        cnt = counts[cid]
        cls = registry.get(cid)
        card = cls() if cls is not None else None
        cached = card_query.query(cid)
        name = (cached.get("name") if cached else None) or (card.name if card else cid)
        if isinstance(card, PokemonCard):
            sec = "Pokémon"
        elif isinstance(card, EnergyCard):
            sec = "Energy"
        else:
            sec = "Trainer"
        item = {"section": sec, "count": cnt, "name": name, "id": cid}
        by_section[sec].append(item)
        entries.append(item)
        card_ids.add(cid)

    formatted_lines: list[str] = [f"Starting Decklist ({deck_name}):"]
    for sec in ("Pokémon", "Trainer", "Energy"):
        sec_items = by_section[sec]
        if not sec_items:
            continue
        sec_total = sum(e["count"] for e in sec_items)
        formatted_lines.append(f"\n{sec}: {sec_total}")
        for item in sorted(sec_items, key=lambda e: (e["name"].lower(), e["id"])):
            formatted_lines.append(f"  {item['count']}x {item['name']} ({item['id']})")

    return {
        "ok": True,
        "deck_name": deck_name,
        "total_cards": sum(e["count"] for e in entries),
        "entries": entries,
        "card_ids": sorted(card_ids),
        "text": "\n".join(formatted_lines),
    }


@dataclass
class DeckValidationResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    total_cards: int = 0
    deck_lines: list[str] = field(default_factory=list)
    deck_info: dict[str, Any] | None = None
    summary: dict[str, Any] = field(default_factory=dict)

    def format_errors(self) -> str:
        lines = ["Deck validation failed (Standard 60-card rules):"]
        for err in self.errors:
            lines.append(f"  - {err}")
        lines.append(
            "Fix the errors above and resubmit. Use `ptcg pool` to see all legal card IDs."
        )
        return "\n".join(lines)


def validate_standard_deck(
    deck_input: Any,
    card_query: CardQueryTool,
    *,
    deck_name: str = "custom",
    allowed_card_ids: set[str] | None = None,
) -> DeckValidationResult:
    """Validate a submitted deck against official Standard 60-card PTCG rules."""
    counts, errors = parse_deck_submission(deck_input)

    total_cards = sum(counts.values())
    if counts and total_cards != STANDARD_DECK_SIZE:
        diff = STANDARD_DECK_SIZE - total_cards
        hint = f"add {diff}" if diff > 0 else f"remove {-diff}"
        errors.append(
            f"Deck must contain exactly {STANDARD_DECK_SIZE} cards (currently {total_cards}; {hint})."
        )

    valid_cards: list[tuple[str, int, Any, dict[str, Any] | None]] = []
    for cid, cnt in sorted(counts.items()):
        cls = registry.get(cid)
        if cls is None:
            errors.append(
                f"Unknown or unsupported card ID {cid!r} (not in playable engine card pool)."
            )
            continue
        if allowed_card_ids is not None and cid not in allowed_card_ids:
            errors.append(f"Card {cid!r} is not allowed in this task's card pool.")
            continue
        card = cls()
        cached = card_query.query(cid)
        valid_cards.append((cid, cnt, card, cached))

    # Enforce Standard copy limits
    by_name_counts: dict[str, int] = {}
    by_name_ids: dict[str, list[str]] = {}
    basic_pokemon_count = 0
    pokemon_count = 0
    trainer_count = 0
    energy_count = 0
    radiant_entries: list[str] = []
    radiant_total = 0
    ace_spec_entries: list[str] = []
    ace_spec_total = 0

    for cid, cnt, card, cached in valid_cards:
        name = card.name
        if isinstance(card, PokemonCard):
            pokemon_count += cnt
            if _is_basic_pokemon(card):
                basic_pokemon_count += cnt
        elif isinstance(card, EnergyCard):
            energy_count += cnt
        else:
            trainer_count += cnt

        if not _is_basic_energy(card):
            by_name_counts[name] = by_name_counts.get(name, 0) + cnt
            by_name_ids.setdefault(name, []).append(f"{cnt}x {cid}")

        if _is_radiant_pokemon(card, cached):
            radiant_total += cnt
            radiant_entries.append(f"{cnt}x {name} ({cid})")

        if _is_ace_spec(cid, card, cached):
            ace_spec_total += cnt
            ace_spec_entries.append(f"{cnt}x {name} ({cid})")

    if valid_cards and basic_pokemon_count < 1:
        errors.append("Deck must include at least 1 Basic Pokémon.")

    for name, combined_cnt in sorted(by_name_counts.items()):
        if combined_cnt > STANDARD_MAX_COPIES:
            detail = ", ".join(by_name_ids[name])
            errors.append(
                f"Too many copies of {name!r}: {combined_cnt} total ({detail}); "
                f"maximum {STANDARD_MAX_COPIES} per card name."
            )

    if radiant_total > 1:
        errors.append(
            f"At most 1 Radiant Pokémon allowed per deck (found {radiant_total}: "
            f"{', '.join(radiant_entries)})."
        )

    if ace_spec_total > 1:
        errors.append(
            f"At most 1 ACE SPEC card allowed per deck (found {ace_spec_total}: "
            f"{', '.join(ace_spec_entries)})."
        )

    if errors:
        return DeckValidationResult(
            ok=False,
            errors=errors,
            total_cards=total_cards,
        )

    # Build canonical ptcg-engine lines: "<count> <name> <SET> <NUM>"
    canonical_lines: list[str] = []
    for cid, cnt, card, _cached in valid_cards:
        set_code, num = cid.split("-", 1)
        canonical_lines.append(f"{cnt} {card.name} {set_code} {num}")

    # Final engine-load sanity check
    try:
        loaded = load_deck(canonical_lines)
        if len(loaded.cards) != STANDARD_DECK_SIZE:
            return DeckValidationResult(
                ok=False,
                errors=[
                    f"Engine loaded {len(loaded.cards)} cards instead of {STANDARD_DECK_SIZE}."
                ],
                total_cards=total_cards,
            )
    except Exception as exc:
        return DeckValidationResult(
            ok=False,
            errors=[f"Engine failed to load deck: {exc}"],
            total_cards=total_cards,
        )

    deck_info = build_deck_info_from_lines(canonical_lines, card_query, deck_name=deck_name)
    summary = {
        "total_cards": total_cards,
        "pokemon_count": pokemon_count,
        "basic_pokemon_count": basic_pokemon_count,
        "trainer_count": trainer_count,
        "energy_count": energy_count,
        "unique_cards": len(valid_cards),
        "radiant_count": radiant_total,
        "ace_spec_count": ace_spec_total,
    }
    return DeckValidationResult(
        ok=True,
        errors=[],
        total_cards=total_cards,
        deck_lines=canonical_lines,
        deck_info=deck_info,
        summary=summary,
    )

from __future__ import annotations

import json
import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).parents[3]

_ID_PATTERN = re.compile(r"^\s*([A-Za-z0-9]+)[-\s]+(\d+)\s*$")


def normalize_card_id(raw: str) -> str:
    """Normalize card IDs like 'OBF-80', 'PAF 7', or 'paf-054' to 'OBF-080' / 'PAF-007'."""
    text = raw.strip()
    match = _ID_PATTERN.match(text)
    if not match:
        return text.upper()
    set_code, num = match.group(1).upper(), match.group(2)
    return f"{set_code}-{num.zfill(3)}"


class CardQueryTool:
    def __init__(self, cache_path: str | Path | None = None):
        if cache_path is None:
            cache_path = PROJECT_ROOT / "card_data_cache.json"
        self._cache_path = Path(cache_path)
        self._cards: dict[str, dict] = {}
        self._name_index: dict[str, list[str]] = {}
        self._load_cache()

    def _load_cache(self) -> None:
        with open(self._cache_path, "r", encoding="utf-8") as f:
            self._cards = json.load(f)
        self._name_index = {}
        for cid, card in self._cards.items():
            name = (card.get("name") or "").strip().lower()
            if name:
                self._name_index.setdefault(name, []).append(cid)

    def query(self, card_id: str) -> dict | None:
        """Look up a single card by exact ID, normalized ID (e.g. 'OBF-80'), or card name."""
        matches = self.query_many(card_id)
        if not matches:
            return None
        return matches[0][1]

    def query_many(
        self,
        query_str: str,
        *,
        preferred_ids: set[str] | None = None,
    ) -> list[tuple[str, dict]]:
        """Look up card(s) by exact ID, normalized SET-NUM ID, exact name, or name substring.

        When multiple prints match by name, prints in `preferred_ids` (e.g. cards
        present in the current match's decks) are ranked first.
        """
        raw = query_str.strip()
        if not raw:
            return []

        # 1. Exact ID match
        if raw in self._cards:
            return [(raw, self._cards[raw])]

        # 2. Normalized ID match (handles 'OBF-80', 'PAF 54', lowercase 'paf-007')
        norm = normalize_card_id(raw)
        if norm in self._cards:
            return [(norm, self._cards[norm])]

        def _sort_key(cid: str) -> tuple[int, str]:
            in_pref = 0 if (preferred_ids and cid in preferred_ids) else 1
            return (in_pref, cid)

        # 3. Exact case-insensitive card name match
        low = raw.lower()
        exact_ids = self._name_index.get(low)
        if exact_ids:
            ordered = sorted(exact_ids, key=_sort_key)
            return [(cid, self._cards[cid]) for cid in ordered]

        # 4. Substring case-insensitive name match
        sub_ids = [
            cid
            for cid, data in self._cards.items()
            if low in (data.get("name") or "").lower()
        ]
        if sub_ids:
            ordered = sorted(sub_ids, key=_sort_key)
            return [(cid, self._cards[cid]) for cid in ordered]

        return []

    def format_result(self, card_data: dict, card_id: str | None = None) -> str:
        lines = []

        name = card_data.get("name", "Unknown")
        set_name = card_data.get("set_name", "")
        number = card_data.get("number", "")
        display_id = card_id or (f"{set_name}-{number}" if set_name and number else "")

        card_type = card_data.get("card_type", "Unknown")
        # Correct upstream TCGdex cache quirk where SVE basic energies are tagged "Special Energy".
        if set_name == "SVE" and card_type == "Special Energy":
            card_type = "Basic Energy"

        lines.append(f"Name: {name}" + (f" ({display_id})" if display_id else ""))
        lines.append(f"Type: {card_type}")

        if card_type == "Pokémon":
            if stage := card_data.get("stage"):
                lines.append(f"Stage: {stage}")
            if hp := card_data.get("hp"):
                lines.append(f"HP: {hp}")
            if types := card_data.get("types"):
                lines.append(f"Pokemon Type: {', '.join(types)}")
            if evolve_from := card_data.get("evolve_from"):
                lines.append(f"Evolves From: {evolve_from}")

            if abilities := card_data.get("abilities"):
                lines.append("\nAbilities:")
                for ability in abilities:
                    lines.append(
                        f"  - {ability.get('name', 'Unknown')}: {ability.get('effect', 'No effect text')}"
                    )

            if attacks := card_data.get("attacks"):
                lines.append("\nAttacks:")
                for attack in attacks:
                    raw_cost = attack.get("cost") or []
                    cost = ", ".join(raw_cost) if raw_cost else "Free (0 Energy)"
                    attack_name = attack.get("name", "Unknown")
                    damage_info = attack.get("damage", {})
                    if isinstance(damage_info, dict):
                        damage = damage_info.get("amount", "?")
                        suffix = damage_info.get("suffix", "")
                        damage_str = f"{damage}{suffix}"
                    else:
                        damage_str = str(damage_info) if damage_info else "0"
                    effect = attack.get("effect", "")
                    lines.append(f"  - [{cost}] {attack_name}: {damage_str} damage")
                    if effect:
                        lines.append(f"    Effect: {effect}")

            weakness = card_data.get("weakness")
            if weakness and weakness.get("type"):
                weak_types = weakness.get("type", [])
                weak_value = weakness.get("value", "")
                lines.append(f"\nWeakness: {', '.join(weak_types)} {weak_value}".rstrip())
            else:
                lines.append("\nWeakness: None")

            resistance = card_data.get("resistance")
            if resistance and resistance.get("type"):
                res_types = resistance.get("type", [])
                res_value = resistance.get("value", "")
                lines.append(f"Resistance: {', '.join(res_types)} {res_value}".rstrip())

            retreat = card_data.get("retreat")
            if retreat is not None:
                lines.append(f"Retreat Cost: {retreat}")

        elif card_type in ("Item", "Supporter", "Stadium", "Pokémon Tool"):
            if effect := card_data.get("effect"):
                lines.append(f"\nEffect: {effect}")

        elif card_type in ("Special Energy", "Basic Energy"):
            if effect := card_data.get("effect"):
                lines.append(f"\nEffect: {effect}")
            elif card_type == "Basic Energy":
                lines.append("\nEffect: Provides 1 Basic Energy of this type.")

        if rule_box := card_data.get("rule_box"):
            lines.append(f"\nRule Box: {rule_box}")

        if tags := card_data.get("tags"):
            lines.append(f"\nTags: {', '.join(tags)}")

        return "\n".join(lines)

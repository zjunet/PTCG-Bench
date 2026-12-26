"""Rule-based Oracle player operating strictly over the indexed Referee HTTP API.

Used by Harbor `solution/solve.sh` to verify end-to-end that the container,
referee daemon, indexed API, and verifier all work without touching any engine
internals.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:8765"

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_STRONG_ATTACKERS = {"Charizard ex", "Radiant Charizard", "Pidgeot ex"}
_PIVOT_POKEMON = {"Cleffa", "Manaphy", "Pidgey", "Bidoof", "Jirachi", "Rotom V", "Lumineon V"}

# Valid Standard 60-card deck submitted by Oracle when a task uses deck_building phase.
_ORACLE_CUSTOM_DECK = """\
3 Charmander PAF 007
1 Charmander OBF 026
1 Charmeleon PAF 008
3 Charizard ex PAF 054
2 Pidgey MEW 016
2 Pidgeot ex OBF 164
1 Radiant Charizard CRZ 020
1 Bidoof CRZ 111
1 Bibarel BRS 121
1 Rotom V CRZ 045
1 Lumineon V BRS 040
1 Cleffa OBF 080
1 Manaphy BRS 041
1 Jirachi PAR 126
4 Arven OBF 186
3 Iono PAF 080
2 Boss's Orders PAL 265
1 Professor Turo's Scenario PAR 257
4 Buddy-Buddy Poffin TEF 144
4 Rare Candy PAF 089
4 Ultra Ball PAF 091
2 Super Rod PAL 188
1 Counter Catcher PAR 160
1 Lost Vacuum CRZ 135
1 Prime Catcher TEF 157
1 Forest Seal Stone SIT 156
1 Defiance Band SVI 169
1 Collapsed Stadium BRS 137
2 Nest Ball PAF 084
8 Fire Energy SVE 002
"""


def _req_once(method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    url = os.environ.get("PTCG_REFEREE_URL", DEFAULT_BASE_URL).rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    token = os.environ.get("PTCG_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with _OPENER.open(req, timeout=45.0) as resp:
        return getattr(resp, "status", 200), json.loads(resp.read().decode("utf-8"))


def _req(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    status, data = _req_once(method, path, payload)
    while status == 202 or data.get("status") == "waiting":
        status, data = _req_once("GET", "/api/state")
    return data


def _has_bench_attacker(payload: dict[str, Any]) -> bool:
    my = (payload.get("state") or {}).get("my") or {}
    for p in my.get("bench") or []:
        if p.get("name") in _STRONG_ATTACKERS and len(p.get("energy") or []) >= 2:
            return True
    return False


def _active_name(payload: dict[str, Any]) -> str:
    my = (payload.get("state") or {}).get("my") or {}
    active = my.get("active") or []
    return active[0].get("name", "") if active else ""


def _deck_count(payload: dict[str, Any]) -> int:
    my = (payload.get("state") or {}).get("my") or {}
    return int(my.get("deck_count", 60))


def _score_action(desc: str, payload: dict[str, Any]) -> float:
    low = desc.lower()
    tips = (payload.get("choosing_tips") or "").lower()
    deck_left = _deck_count(payload)
    bench_attacker_ready = _has_bench_attacker(payload)
    active_name = _active_name(payload)

    # Card selection prompts
    if payload.get("choosing_card"):
        if "discard" in tips or "lost zone" in tips:
            for card, penalty in [
                ("charizard ex", -500),
                ("rare candy", -450),
                ("pidgeot ex", -400),
                ("charmander", -350),
                ("pidgey", -300),
                ("arven", -250),
                ("buddy-buddy poffin", -220),
                ("ultra ball", -180),
            ]:
                if card in low:
                    return penalty
            return 50.0

        # Switching active Pokemon (e.g. after retreat, Prime Catcher, or KO)
        if "active" in tips or "switch" in tips or ("bench" in tips and "new active" in tips):
            energy_bonus = 120.0 if "energy=[" in low else 0.0
            for card, weight in [
                ("charizard ex", 900),
                ("radiant charizard", 780),
                ("pidgeot ex", 620),
                ("charmeleon", 450),
                ("charmander", 350),
                ("cleffa", 200),
            ]:
                if card in low:
                    return float(weight) + energy_bonus

        # Picking cards to put in play / search / evolve / attach energy
        score = 0.0
        for kw, weight in [
            ("charizard ex", 500),
            ("pidgeot ex", 430),
            ("rare candy", 400),
            ("charmander", 360),
            ("pidgey", 310),
            ("radiant charizard", 290),
            ("basic fire energy", 260),
            ("fire energy", 260),
            ("buddy-buddy poffin", 250),
            ("arven", 240),
            ("ultra ball", 220),
            ("boss's orders", 200),
            ("prime catcher", 190),
            ("cleffa", 160),
            ("rotom v", 150),
        ]:
            if kw in low:
                score += weight
        score += 40.0 * desc.count("], [")
        # Avoid empty choice unless deck is very low
        if (desc.strip().endswith(":") or "chose no cards" in low) and deck_left > 8:
            score -= 50.0
        return score

    # Normal gameplay actions
    if "passed the turn" in low or ("pass" in low and "turn" in low):
        return -1000.0

    # Evolution & Rare Candy (highest priority setup)
    if "evolved" in low or "evolve" in low:
        if "charizard ex" in low:
            return 960.0
        if "pidgeot ex" in low:
            return 880.0
        if "charmeleon" in low or "bibarel" in low:
            return 620.0
        return 480.0

    if "rare candy" in low:
        return 920.0

    # Retreat pivot (or free-retreat Pidgeot ex) when a ready attacker is waiting on bench!
    if "retreated" in low or "retreat" in low:
        if bench_attacker_ready and (
            active_name in _PIVOT_POKEMON or active_name == "Pidgeot ex"
        ):
            return 860.0
        if active_name == "Cleffa" and deck_left <= 15:
            return 780.0
        return 80.0

    # Damaging attacks vs 0-damage utility attacks
    if "attacked" in low or "attack" in low:
        dmg_match = re.search(r"for (\d+) damage", low)
        damage = int(dmg_match.group(1)) if dmg_match else 0
        if "grasping draw" in low:
            if bench_attacker_ready or deck_left <= 12:
                return -200.0
            return 320.0
        if damage == 0:
            return 220.0
        base = 700.0 + min(damage, 330)
        if "charizard ex" in low or "burning darkness" in low:
            base += 200.0
        elif "radiant charizard" in low or "combustion blast" in low:
            base += 150.0
        elif "pidgeot ex" in low:
            base += 80.0
        return base

    # Key abilities
    if "quick search" in low:
        return 840.0 if deck_left > 6 else -100.0
    if "ability" in low:
        if "instant charge" in low:
            return 340.0 if (not bench_attacker_ready and deck_left > 12) else -150.0
        return 520.0

    # High-value trainers (avoid decking out when deck is tiny)
    if "arven" in low:
        return 810.0 if deck_left > 6 else 100.0
    if "buddy-buddy poffin" in low:
        return 790.0 if deck_left > 6 else 100.0
    if "ultra ball" in low:
        return 720.0 if deck_left > 6 else 100.0
    if "nest ball" in low:
        return 700.0 if deck_left > 6 else 100.0
    if "lost vacuum" in low or "prime catcher" in low:
        return 50.0  # avoid needlessly losing own tools or switching out an energized attacker

    # Energy attachment
    if "attached" in low and "energy" in low:
        if "to [charizard ex" in low:
            return 820.0
        if "to [radiant charizard" in low:
            return 740.0
        if "to [charmander" in low or "to [charmeleon" in low:
            return 680.0
        if "to [pidgeot ex" in low:
            return 420.0
        return 250.0

    # Playing basics to bench/active
    if "played [" in low and ("bench" in low or "active" in low):
        for kw, weight in [
            ("charmander", 760),
            ("pidgey", 710),
            ("radiant charizard", 640),
            ("bidoof", 540),
            ("cleffa", 480),
            ("rotom v", 440),
        ]:
            if kw in low:
                return float(weight)
        return 360.0

    if re.search(r"\b(item|supporter|tool|stadium)\b", low):
        if "super rod" in low and deck_left <= 10:
            return 780.0
        return 340.0

    return 200.0


def run_oracle() -> dict[str, Any]:
    state = _req("GET", "/api/state")
    if (
        state.get("phase") == "deck_building"
        and not state.get("deck_submitted")
        and not state.get("game_over")
    ):
        state = _req("POST", "/api/deck/submit", {"deck": _ORACLE_CUSTOM_DECK})
        if not state.get("ok"):
            print(f"Oracle deck submission error: {state.get('message')}", file=sys.stderr)
            return state
    while not state.get("game_over"):
        actions = state.get("available_actions") or []
        if not actions:
            break
        best = max(actions, key=lambda a: (_score_action(a["description"], state), -a["id"]))
        state = _req("POST", "/api/act", {"action_id": best["id"]})
        if not state.get("ok"):
            print(f"Oracle action error: {state.get('message')}", file=sys.stderr)
            break
    return state


def main() -> None:
    final = run_oracle()
    print(final.get("rendered", ""))
    outcome = final.get("outcome") or {}
    if not outcome.get("finished"):
        sys.exit(1)


if __name__ == "__main__":
    main()

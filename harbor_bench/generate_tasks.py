"""Generate Harbor task directories for PTCG-Bench (indexed interaction mode).

Supports both:
  - Fixed-deck mode (`--mode fixed`, default): agent plays a pre-assigned 60-card deck.
  - Standard 60-card deck-building mode (`--mode deck-build`): agent first browses
    the playable card pool, builds & submits a legal Standard 60-card deck, and then
    plays a full game against the built-in opponent.

Usage:
    uv run python harbor_bench/generate_tasks.py
    uv run python harbor_bench/generate_tasks.py --mode deck-build
    uv run python harbor_bench/generate_tasks.py --mode all --image ptcg-bench-harbor:latest
"""

from __future__ import annotations

import argparse
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ORACLE_SOURCE = REPO_ROOT / "ptcgbench" / "harbor" / "oracle_player.py"


@dataclass(frozen=True)
class TaskSpec:
    slug: str
    deck1: str
    deck2: str
    opponent: str
    agent_side: str
    seed: int
    difficulty: str = "medium"
    max_steps: int = 500
    agent_timeout_sec: float = 900.0
    deck_build_mode: bool = False
    deck_build_timeout_sec: float = 300.0
    max_deck_submissions: int = 20


DEFAULT_TASKS: list[TaskSpec] = [
    TaskSpec(
        slug="ptcg-charizard-vs-random-p1-s1",
        deck1="charizard_ex",
        deck2="charizard_ex",
        opponent="random",
        agent_side="player1",
        seed=1,
        difficulty="easy",
    ),
    TaskSpec(
        slug="ptcg-charizard-vs-random-p1-s9",
        deck1="charizard_ex",
        deck2="charizard_ex",
        opponent="random",
        agent_side="player1",
        seed=9,
        difficulty="easy",
    ),
    TaskSpec(
        slug="ptcg-charizard-vs-random-p2-s5",
        deck1="charizard_ex",
        deck2="charizard_ex",
        opponent="random",
        agent_side="player2",
        seed=5,
        difficulty="easy",
    ),
    TaskSpec(
        slug="ptcg-charizard-vs-random-p2-s6",
        deck1="charizard_ex",
        deck2="charizard_ex",
        opponent="random",
        agent_side="player2",
        seed=6,
        difficulty="easy",
    ),
    TaskSpec(
        slug="ptcg-charizard-vs-heuristic-p2-s5",
        deck1="charizard_ex",
        deck2="charizard_ex",
        opponent="charizard_heuristic",
        agent_side="player2",
        seed=5,
        difficulty="hard",
    ),
]


DECK_BUILD_TASKS: list[TaskSpec] = [
    TaskSpec(
        slug="ptcg-deckbuild-vs-random-p1-s1",
        deck1="custom",
        deck2="charizard_ex",
        opponent="random",
        agent_side="player1",
        seed=1,
        difficulty="medium",
        agent_timeout_sec=1200.0,
        deck_build_mode=True,
    ),
    TaskSpec(
        slug="ptcg-deckbuild-vs-random-p2-s5",
        deck1="charizard_ex",
        deck2="custom",
        opponent="random",
        agent_side="player2",
        seed=5,
        difficulty="medium",
        agent_timeout_sec=1200.0,
        deck_build_mode=True,
    ),
    TaskSpec(
        slug="ptcg-deckbuild-vs-heuristic-p2-s5",
        deck1="charizard_ex",
        deck2="custom",
        opponent="charizard_heuristic",
        agent_side="player2",
        seed=5,
        difficulty="hard",
        agent_timeout_sec=1500.0,
        deck_build_mode=True,
    ),
]


def _render_instruction(spec: TaskSpec) -> str:
    my_deck = spec.deck1 if spec.agent_side == "player1" else spec.deck2
    opp_deck = spec.deck2 if spec.agent_side == "player1" else spec.deck1

    if spec.deck_build_mode:
        return f"""# Pokemon TCG Deck-Building & Battle — Standard 60-Card Mode

First **build and submit your own Standard 60-card Pokemon TCG deck**, then play and win a full game as **{spec.agent_side.upper()}** against opponent `{spec.opponent}`.

## Phase 1: Standard 60-Card Deck Building

The referee starts in **`deck_building`** phase. You must submit a valid 60-card deck before gameplay begins.

### Standard 60-Card Construction Rules
- **Exact 60 cards** total, using only card IDs from the playable engine card pool.
- **At least 1 Basic Pokémon** (required to start the game).
- **At most 4 copies per card name** combined across prints (Basic Energy cards `SVE-002`/`SVE-004`/`SVE-005`/`SVE-007`/`SVE-008` have no copy limit).
- **At most 1 Radiant Pokémon** total across your entire deck.
- **At most 1 ACE SPEC card** total across your entire deck.

### Deck-Building Commands (CLI & MCP)
- `ptcg pool [--category all|pokemon|trainer|energy] [--subtype ...] [--search <kw>]` / `ptcg_list_card_pool(...)` — Browse all playable cards with IDs, HP/Stage/Types, abilities, and rule tags (`[ACE SPEC]`, `[Radiant]`, `[Unlimited]`).
- `ptcg card <id_or_name>` / `ptcg_query_card(card_id)` — Inspect full card text, attacks, abilities, weakness, and retreat cost.
- `ptcg submit-deck --file deck.txt` (or `--deck "4 PAF-007\\n..."`) / `ptcg_submit_deck(deck)` — Validate and lock in your 60-card deck. Accepts standard decklist lines (`4 Charmander PAF 007` or `4 PAF-007`) or JSON (`[{{"card_id": "PAF-007", "count": 4}}]` or `{{"PAF-007": 4}}`). If validation fails, fix the reported errors and resubmit. Once accepted, the match begins immediately and returns your opening board state.

## Phase 2: Battle (Indexed Mode)

### CLI Commands (available in bash)
- `ptcg state` — Inspect the current board (`[Active]` / `[Bench #N]`, `HP=current/max`, `[no-evolve]` = cannot evolve this turn, `Retreat`, `Weak`, `2-Prize`), your hand, recent opponent actions, and numbered `Available Actions`.
- `ptcg act <action_id>` — Execute action `<action_id>` (zero-based integer from `Available Actions`). The referee automatically resolves opponent turns and forced/hidden prompts, then prints the next board state and new `Available Actions`.
- `ptcg deck` — View your locked 60-card decklist with card counts and exact card IDs.
- `ptcg card <id_or_name>` — Look up full card text, attacks, abilities, weakness, and retreat cost.
- `ptcg discard [me|opponent]` — Inspect your or your opponent's discard pile.
- `ptcg history --last 20` — Review recent game actions.
- `ptcg status` — Check compact game progress, phase, and prize counts.

### MCP Tools (equivalent to CLI)
- `ptcg_list_card_pool(...)`, `ptcg_submit_deck(deck)`, `ptcg_get_state()`, `ptcg_act(action_id)`, `ptcg_get_deck()`, `ptcg_query_card(card_id)`, `ptcg_query_discard(player)`, `ptcg_get_history(last_n)`.

## Core Pokemon TCG Rules
1. **Win Conditions**:
   - Take all 6 Prize cards by Knocking Out opponent Pokemon (ex/V Pokemon give 2 Prizes).
   - Knock Out all of your opponent's Pokemon in play (no Bench left).
   - Your opponent cannot draw a card at the start of their turn.
2. **Per-Turn Limits & Turn 0**:
   - Attach at most 1 Energy from hand per turn (abilities/trainers may attach extra).
   - Play at most 1 Supporter and 1 Stadium per turn, and Retreat at most once per turn.
   - Basic Pokemon marked `[no-evolve]` were put into play this turn and cannot evolve yet (they can still attack if they have the required Energy).
   - The player who goes first (randomly chosen; can be PLAYER1 or PLAYER2) cannot attack or play a Supporter on Turn 0 (the opening turn of the game).

## Task Rules & Completion Condition
- **Build the deck and play the game yourself step-by-step.** Do NOT write automated scripts/bots to play the game on your behalf.
- Always choose valid integer indices from the latest `Available Actions` list.
- Keep playing until the output explicitly prints **`=== GAME OVER ===`**. Do not stop early.
"""

    return f"""# Pokemon TCG Battle — Indexed Mode

Win a full game of Pokemon Trading Card Game (PTCG) playing as **{spec.agent_side.upper()}** (`{my_deck}` vs opponent `{opp_deck}`).

## How to Interact with the Game

A local PTCG referee service is already running inside the container. You may interact with it using either the **`ptcg` CLI** or the **`ptcg` MCP server** (if connected to your agent harness).

### CLI Commands (available in bash)
- `ptcg state` — Inspect the current board (`[Active]` / `[Bench #N]`, `HP=current/max`, `[no-evolve]` = cannot evolve this turn, `Retreat`, `Weak`, `2-Prize`), your hand, recent opponent actions, and numbered `Available Actions`.
- `ptcg act <action_id>` — Execute action `<action_id>` (zero-based integer from `Available Actions`). The referee automatically resolves opponent turns and forced/hidden prompts, then prints the next board state and new `Available Actions`.
- `ptcg deck` — View your starting 60-card decklist with card counts and exact card IDs.
- `ptcg card <id_or_name>` — Look up full card text, attacks, abilities, weakness, and retreat cost by card ID (e.g., `ptcg card PAF-054`) or card name (e.g., `ptcg card "Charizard ex"` or `ptcg card Cleffa`).
- `ptcg discard [me|opponent]` — Inspect your or your opponent's discard pile.
- `ptcg history --last 20` — Review recent game actions.
- `ptcg status` — Check compact game progress and prize counts.

### MCP Tools (equivalent to CLI)
- `ptcg_get_state()`, `ptcg_act(action_id)`, `ptcg_get_deck()`, `ptcg_query_card(card_id)`, `ptcg_query_discard(player)`, `ptcg_get_history(last_n)`.

## Core Pokemon TCG Rules & Strategy Tips
1. **Win Conditions**:
   - Take all 6 Prize cards by Knocking Out opponent Pokemon (ex/V Pokemon give 2 Prizes).
   - Knock Out all of your opponent's Pokemon in play (no Bench left).
   - Your opponent cannot draw a card at the start of their turn.
2. **Per-Turn Limits & Turn 0**:
   - Attach at most 1 Energy from hand per turn (abilities/trainers may attach extra).
   - Play at most 1 Supporter and 1 Stadium per turn, and Retreat at most once per turn.
   - Basic Pokemon marked `[no-evolve]` were put into play this turn and cannot evolve yet (they can still attack if they have the required Energy).
   - The player who goes first (randomly chosen; can be PLAYER1 or PLAYER2) cannot attack or play a Supporter on Turn 0 (the opening turn of the game).
   - Attack action descriptions show base damage; dynamic card effects (such as `Burning Darkness` +30 per prize opponent has taken), Tools (`Defiance Band`), and Weakness apply automatically at resolution.
3. **Key `charizard_ex` Deck Lines**:
   - Set up `Charmander` and `Pidgey` early using `Buddy-Buddy Poffin`, `Arven`, and `Ultra Ball`.
   - Use `Rare Candy` to evolve `Charmander` directly into `Charizard ex` (`PAF-054`; its `Infernal Reign` ability accelerates up to 3 Basic Fire Energy from deck!) and `Pidgey` into `Pidgeot ex` (`OBF-164`; `Quick Search` finds any 1 card per turn).
   - Avoid calling `Pass turn` while you still have productive setup, evolution, energy attachment, or attack actions available.

## Task Rules & Completion Condition
- **Play the game yourself step-by-step.** Do NOT write automated scripts/bots to play the game on your behalf.
- Always choose valid integer indices from the latest `Available Actions` list.
- Keep playing until the output explicitly prints **`=== GAME OVER ===`**. Do not stop early.
"""


def _render_task_toml(spec: TaskSpec, image: str) -> str:
    extra_keywords = ', "deck-building"' if spec.deck_build_mode else ""
    extra_tags = ', "deck-building"' if spec.deck_build_mode else ""
    desc = (
        f"Build a Standard 60-card deck and win a full Pokemon TCG game "
        f"(vs {spec.opponent}, {spec.agent_side}, seed {spec.seed}) via the indexed referee API/MCP."
        if spec.deck_build_mode
        else f"Play and win a full Pokemon TCG game ({spec.deck1} vs {spec.opponent}, {spec.agent_side}, seed {spec.seed}) via the indexed referee API/MCP."
    )
    deck_build_env = ""
    if spec.deck_build_mode:
        deck_build_env = (
            f'PTCG_DECK_BUILD_MODE = "true"\n'
            f'PTCG_DECK_BUILD_TIMEOUT_SEC = "{spec.deck_build_timeout_sec:.1f}"\n'
            f'PTCG_MAX_DECK_SUBMISSIONS = "{spec.max_deck_submissions}"\n'
        )
    return f"""schema_version = "1.4"

[task]
name = "ptcg-bench/{spec.slug}"
version = "1.0.0"
description = "{desc}"
keywords = ["ptcg", "pokemon-tcg", "card-game", "strategy", "mcp", "indexed"{extra_keywords}]

[metadata]
difficulty = "{spec.difficulty}"
category = "game-playing"
tags = ["ptcg-bench", "{spec.deck1}", "opponent-{spec.opponent}", "{spec.agent_side}"{extra_tags}]

[agent]
timeout_sec = {spec.agent_timeout_sec:.1f}
user = "agent"

[verifier]
timeout_sec = 60.0
user = "root"

[environment]
docker_image = "{image}"
network_mode = "public"
cpus = 1
memory_mb = 2048
storage_mb = 4096

[environment.env]
PTCG_DECK1 = "{spec.deck1}"
PTCG_DECK2 = "{spec.deck2}"
PTCG_OPPONENT = "{spec.opponent}"
PTCG_AGENT_SIDE = "{spec.agent_side}"
PTCG_SEED = "{spec.seed}"
PTCG_MAX_STEPS = "{spec.max_steps}"
PTCG_AUTO_SINGLE_ACTION = "true"
{deck_build_env}
[environment.healthcheck]
command = "curl -sf --noproxy '*' http://127.0.0.1:8765/health"
interval_sec = 1.0
timeout_sec = 5.0
start_period_sec = 2.0
start_interval_sec = 1.0
retries = 15

[[environment.mcp_servers]]
name = "ptcg"
transport = "streamable-http"
url = "http://127.0.0.1:8765/mcp"
"""


def _render_solve_sh() -> str:
    return """#!/bin/bash
set -euo pipefail

python3 /solution/oracle_player.py
"""


def _render_test_sh() -> str:
    return """#!/bin/bash
set -euo pipefail

OUTCOME_FILE="/var/lib/ptcg/outcome.json"
ACTION_LOG="/var/lib/ptcg/action_log.jsonl"
AGENT_DECK="/var/lib/ptcg/agent_deck.txt"
mkdir -p /logs/verifier

if [ ! -f "$OUTCOME_FILE" ]; then
  echo '{"reward": 0.0, "finished": 0}' > /logs/verifier/reward.json
  echo "ERROR: Outcome file not found at $OUTCOME_FILE" >&2
  exit 0
fi

cp "$OUTCOME_FILE" /logs/verifier/outcome.json
if [ -f "$ACTION_LOG" ]; then
  cp "$ACTION_LOG" /logs/verifier/action_log.jsonl
fi
if [ -f "$AGENT_DECK" ]; then
  cp "$AGENT_DECK" /logs/verifier/agent_deck.txt
fi

python3 - <<'PY'
import json
from pathlib import Path

outcome = json.loads(Path("/var/lib/ptcg/outcome.json").read_text(encoding="utf-8"))
reward_payload = {
    "reward": float(outcome.get("win", 0.0)) if outcome.get("finished") else 0.0,
    "finished": 1 if outcome.get("finished") else 0,
    "prizes_taken": int(outcome.get("prizes_taken", 0)),
    "opponent_prizes_taken": int(outcome.get("opponent_prizes_taken", 0)),
    "prize_diff": int(outcome.get("prize_diff", 0)),
    "agent_decisions": int(outcome.get("agent_decisions", 0)),
    "total_steps": int(outcome.get("total_steps", 0)),
    "illegal_actions": int(outcome.get("illegal_actions", 0)),
    "legal_action_rate": float(outcome.get("legal_action_rate", 0.0)),
}
if outcome.get("deck_build_mode"):
    reward_payload["deck_submitted"] = 1 if outcome.get("deck_submitted") else 0
    reward_payload["invalid_deck_submissions"] = int(outcome.get("invalid_deck_submissions", 0))
    reward_payload["deck_build_duration_sec"] = float(outcome.get("deck_build_duration_sec", 0.0))
Path("/logs/verifier/reward.json").write_text(
    json.dumps(reward_payload, indent=2), encoding="utf-8"
)
print(json.dumps(reward_payload, indent=2))
PY
"""


def _render_task_readme(spec: TaskSpec, image: str) -> str:
    mode_desc = (
        f"Builds a custom Standard 60-card deck from the engine card pool, then plays a full Pokemon TCG game as `{spec.agent_side}` against `{spec.opponent}` (seed `{spec.seed}`) via the indexed `ptcg` CLI or MCP server."
        if spec.deck_build_mode
        else f"Plays a full Pokemon TCG game as `{spec.agent_side}` using `{spec.deck1}` against `{spec.opponent}` (`{spec.deck2}`, seed `{spec.seed}`) via the indexed `ptcg` CLI or MCP server."
    )
    folder = "tasks_deck_build" if spec.deck_build_mode else "tasks"
    return f"""# {spec.slug}

## What the agent does
{mode_desc} See [instruction.md](instruction.md).

## Environment
- Image: `{image}` (built from `harbor_bench/docker/Dockerfile`)
- Privilege separation: Referee daemon runs as `root` (`/opt/ptcg-referee`, `/var/lib/ptcg` mode `0700`); evaluated agent runs as non-root `agent` user and interacts only through `http://127.0.0.1:8765` (`/api/*` via `ptcg` CLI, `/mcp` via MCP Streamable HTTP).
- Timeout: `{spec.agent_timeout_sec:.0f}s`

## Verifier
Runs as `root`, copies `/var/lib/ptcg/outcome.json`, `action_log.jsonl`, and (in deck-building mode) `agent_deck.txt` into `/logs/verifier/`, and writes `/logs/verifier/reward.json`.

## Running
```bash
# Oracle verification
harbor run -p harbor_bench/{folder}/{spec.slug} -a oracle

# DeepSeek evaluation via Terminus-2
env -u all_proxy -u ALL_PROXY harbor run -p harbor_bench/{folder}/{spec.slug} -a terminus-2 -m deepseek/deepseek-chat
```
"""


def generate_task(spec: TaskSpec, output_dir: Path, image: str) -> Path:
    task_dir = output_dir / spec.slug
    (task_dir / "environment").mkdir(parents=True, exist_ok=True)
    (task_dir / "solution").mkdir(parents=True, exist_ok=True)
    (task_dir / "tests").mkdir(parents=True, exist_ok=True)

    (task_dir / "instruction.md").write_text(_render_instruction(spec), encoding="utf-8")
    (task_dir / "task.toml").write_text(_render_task_toml(spec, image), encoding="utf-8")
    (task_dir / "README.md").write_text(_render_task_readme(spec, image), encoding="utf-8")

    solve_sh = task_dir / "solution" / "solve.sh"
    solve_sh.write_text(_render_solve_sh(), encoding="utf-8")
    solve_sh.chmod(solve_sh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    shutil.copy2(ORACLE_SOURCE, task_dir / "solution" / "oracle_player.py")

    test_sh = task_dir / "tests" / "test.sh"
    test_sh.write_text(_render_test_sh(), encoding="utf-8")
    test_sh.chmod(test_sh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    return task_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate PTCG-Bench Harbor task directories.")
    parser.add_argument(
        "--mode",
        choices=["fixed", "deck-build", "all"],
        default="fixed",
        help="Which task set to generate (default: fixed).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Destination directory for generated Harbor tasks (defaults to harbor_bench/tasks or harbor_bench/tasks_deck_build).",
    )
    parser.add_argument(
        "--image",
        type=str,
        default="ptcg-bench-harbor:latest",
        help="Prebuilt Docker image referenced by task.toml.",
    )
    args = parser.parse_args()

    if args.mode in {"fixed", "all"}:
        fixed_dir = args.output_dir or (REPO_ROOT / "harbor_bench" / "tasks")
        fixed_dir.mkdir(parents=True, exist_ok=True)
        for spec in DEFAULT_TASKS:
            path = generate_task(spec, fixed_dir, args.image)
            print(f"Generated {path}")

    if args.mode in {"deck-build", "all"}:
        db_dir = args.output_dir or (REPO_ROOT / "harbor_bench" / "tasks_deck_build")
        db_dir.mkdir(parents=True, exist_ok=True)
        for spec in DECK_BUILD_TASKS:
            path = generate_task(spec, db_dir, args.image)
            print(f"Generated {path}")


if __name__ == "__main__":
    main()

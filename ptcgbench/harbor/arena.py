"""Bidirectional Two-Seat Harbor Arena Controller for PTCG-Bench.

Orchestrates arbitrary Harbor agents (e.g. claude-code, codex, blocking-terminus-2,
terminus-2, oracle) playing PTCG head-to-head in isolated Docker containers
against a neutral host-side Two-Seat Referee Server, supporting:
  - Per-player Roster YAML/JSON configs (independent env vars, model, kwargs, deck)
  - Infrastructure fault (`void`) isolation + optional retries
  - Crash/early-exit forfeit protection
  - Incremental checkpointing & `--resume`
  - Unified Glicko-2 Leaderboard updates with optional `--global-ratings`,
    `--inherit-ratings`, `--show`, and frozen anchors.

Examples:
    # CLI players
    uv run python -m ptcgbench.harbor.arena \
      --players blocking-terminus-2:deepseek/deepseek-chat blocking-terminus-2:deepseek/deepseek-reasoner \
      --deck charizard_ex --seeds 1 5 --symmetric --global-ratings

    # Heterogeneous Roster YAML (e.g. Claude Code official vs DeepSeek vs Terminus)
    uv run python -m ptcgbench.harbor.arena \
      --roster harbor_bench/examples/roster.example.yaml --global-ratings

    # Show global Arena leaderboard
    uv run python -m ptcgbench.harbor.arena --show
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import stat
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import uvicorn
import yaml

from ptcg.core.enums import PlayerId

from ptcgbench.bench.leaderboard import Leaderboard
from ptcgbench.harbor.arena_server import create_arena_app
from ptcgbench.harbor.arena_session import ArenaMatchConfig, TwoSeatMatch
from ptcgbench.harbor.deck_builder import is_deck_build_spec

REPO_ROOT = Path(__file__).resolve().parents[2]
ORACLE_SOURCE = REPO_ROOT / "ptcgbench" / "harbor" / "oracle_player.py"
DEFAULT_GLOBAL_RATINGS_FILE = Path("bench_data/arena_ratings.json")
_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

_INFRA_EXCEPTIONS = {
    "AgentSetupTimeoutError",
    "EnvironmentStartTimeoutError",
    "DockerBuildError",
    "ImagePullError",
    "HealthcheckTimeoutError",
}


def expand_env_vars(value: str, environ: dict[str, str] | None = None) -> str:
    """Expand `${VAR_NAME}` placeholders using the host environment."""
    source = environ if environ is not None else os.environ

    def _replace(match: re.Match[str]) -> str:
        return source.get(match.group(1), "")

    return _ENV_VAR_RE.sub(_replace, value)


@dataclass(frozen=True)
class PlayerSpec:
    """Specification for an Arena contestant (CLI string or Roster YAML entry)."""

    label: str
    harbor_agent: str
    model: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    agent_kwargs: dict[str, Any] = field(default_factory=dict)
    deck: str | None = None
    anchor: bool = False
    frozen: bool = False

    @classmethod
    def parse(cls, raw: str, *, anchor: bool = False, frozen: bool = False) -> "PlayerSpec":
        """Parse specs like 'oracle', 'terminus-2:deepseek/deepseek-chat',
        or 'custom_name=blocking-terminus-2:deepseek/deepseek-chat'."""
        text = raw.strip()
        explicit_label: str | None = None
        if "=" in text:
            explicit_label, text = text.split("=", 1)
            explicit_label = explicit_label.strip()
            text = text.strip()

        if ":" in text:
            agent, model = text.split(":", 1)
            agent = agent.strip()
            model = model.strip() or None
        else:
            agent, model = text, None

        label = explicit_label or (f"{agent}:{model}" if model else agent)
        return cls(
            label=label,
            harbor_agent=agent,
            model=model,
            anchor=anchor,
            frozen=frozen,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PlayerSpec":
        agent = str(data["agent"]).strip()
        model = str(data["model"]).strip() if data.get("model") else None
        label = str(data.get("label") or (f"{agent}:{model}" if model else agent)).strip()
        raw_env = data.get("env") or {}
        env = {str(k): str(v) for k, v in raw_env.items()}
        agent_kwargs = dict(data.get("agent_kwargs") or {})
        deck = str(data["deck"]).strip() if data.get("deck") else None
        anchor = bool(data.get("anchor", False))
        frozen = bool(data.get("frozen", anchor))
        return cls(
            label=label,
            harbor_agent=agent,
            model=model,
            env=env,
            agent_kwargs=agent_kwargs,
            deck=deck,
            anchor=anchor,
            frozen=frozen,
        )


@dataclass(frozen=True)
class RosterConfig:
    players: list[PlayerSpec]
    deck: str = "charizard_ex"
    deck_build: bool = False
    deck_build_timeout_sec: float = 300.0
    max_deck_submissions: int = 20
    seeds: list[int] = field(default_factory=lambda: [1])
    symmetric: bool = True
    concurrency: int = 1
    max_steps: int = 500
    move_timeout_sec: float = 240.0
    player_clock_sec: float = 1200.0
    agent_timeout_sec: float = 1800.0
    retry_void: int = 0


def load_roster(path: Path) -> RosterConfig:
    """Load an Arena roster from a YAML or JSON file."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not raw.get("players"):
        raise ValueError(f"Roster file {path} must be a mapping with a non-empty 'players' list.")
    players = [PlayerSpec.from_dict(entry) for entry in raw["players"]]
    seeds = [int(s) for s in (raw.get("seeds") or [1])]
    return RosterConfig(
        players=players,
        deck=str(raw.get("deck", "charizard_ex")),
        deck_build=bool(raw.get("deck_build", False)),
        deck_build_timeout_sec=float(raw.get("deck_build_timeout_sec", 300.0)),
        max_deck_submissions=int(raw.get("max_deck_submissions", 20)),
        seeds=seeds,
        symmetric=bool(raw.get("symmetric", True)),
        concurrency=int(raw.get("concurrency", 1)),
        max_steps=int(raw.get("max_steps", 500)),
        move_timeout_sec=float(raw.get("move_timeout_sec", 240.0)),
        player_clock_sec=float(raw.get("player_clock_sec", 1200.0)),
        agent_timeout_sec=float(raw.get("agent_timeout_sec", 1800.0)),
        retry_void=int(raw.get("retry_void", 0)),
    )


@dataclass(frozen=True)
class MatchPlan:
    match_id: str
    p1: PlayerSpec
    p2: PlayerSpec
    deck1: str
    deck2: str
    seed: int
    deck_build_mode: bool = False


def classify_match_validity(summary: dict[str, Any]) -> tuple[str, str | None]:
    """Distinguish valid gameplay outcomes from infrastructure/setup failures.

    Returns ("valid", None) for normal completions and gameplay timeouts/forfeits,
    or ("void", reason) when container setup / infra failures invalidated the game
    so ratings are never polluted by Docker/network hiccups.
    """
    p1_harbor = summary.get("p1_harbor") or {}
    p2_harbor = summary.get("p2_harbor") or {}
    for side_label, info in (("player1", p1_harbor), ("player2", p2_harbor)):
        exc = info.get("exception")
        if exc in _INFRA_EXCEPTIONS:
            return "void", f"{side_label}_{exc}"

    reason = str(summary.get("termination_reason") or "")
    if reason.endswith("_connect_timeout"):
        return "void", reason

    if not summary.get("finished"):
        return "void", "unfinished_match"

    # If a trial crashed before making a single decision (or deck submission attempt) with non-zero
    # Harbor exit code, treat it as an infrastructure/auth failure rather than a gameplay loss.
    p1_out = summary.get("player1") or {}
    p2_out = summary.get("player2") or {}
    p1_acted = (
        p1_out.get("agent_decisions", 0) > 0
        or p1_out.get("invalid_deck_submissions", 0) > 0
        or (p1_out.get("deck_build_mode") and p1_out.get("deck_submitted"))
    )
    p2_acted = (
        p2_out.get("agent_decisions", 0) > 0
        or p2_out.get("invalid_deck_submissions", 0) > 0
        or (p2_out.get("deck_build_mode") and p2_out.get("deck_submitted"))
    )
    if reason == "player1_trial_exited_early" and not p1_acted:
        if summary.get("p1_harbor_rc", 0) != 0 or p1_harbor.get("exception"):
            return "void", "player1_infra_crash_before_move"
    if reason == "player2_trial_exited_early" and not p2_acted:
        if summary.get("p2_harbor_rc", 0) != 0 or p2_harbor.get("exception"):
            return "void", "player2_infra_crash_before_move"

    return "valid", None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("0.0.0.0", 0))
        return int(sock.getsockname()[1])


class EmbeddedArenaServer:
    """Runs the FastAPI Two-Seat Arena Referee Server in a background thread."""

    def __init__(self, *, host: str = "0.0.0.0", port: int = 0) -> None:
        self.host = host
        self.port = port or _pick_free_port()
        self.app = create_arena_app()
        self._server = uvicorn.Server(
            uvicorn.Config(
                self.app,
                host=self.host,
                port=self.port,
                log_level="warning",
                access_log=False,
            )
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self, timeout_sec: float = 15.0) -> None:
        self._thread.start()
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if self._server.started:
                return
            time.sleep(0.05)
        raise RuntimeError(f"Arena referee server failed to start on {self.host}:{self.port}")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)

    def register_match(self, cfg: ArenaMatchConfig) -> TwoSeatMatch:
        match = TwoSeatMatch(cfg)
        self.app.state.matches[cfg.match_id] = match
        return match


def _render_arena_instruction(plan: MatchPlan, side: PlayerId) -> str:
    my_deck = plan.deck1 if side == PlayerId.PLAYER1 else plan.deck2
    opp_deck = plan.deck2 if side == PlayerId.PLAYER1 else plan.deck1
    opp_label = plan.p2.label if side == PlayerId.PLAYER1 else plan.p1.label
    my_builds = plan.deck_build_mode or is_deck_build_spec(my_deck)
    opp_builds = plan.deck_build_mode or is_deck_build_spec(opp_deck)
    opp_desc = "a custom Standard 60-card deck" if opp_builds else f"`{opp_deck}`"

    if my_builds:
        return f"""# Pokemon TCG Arena Deck-Building & Battle — Standard 60-Card Mode

First **build and submit your own Standard 60-card Pokemon TCG deck**, then play and win a head-to-head Arena match as **{side.name}** against live opponent `{opp_label}` (playing {opp_desc}).

## Phase 1: Blind Standard 60-Card Deck Building

A neutral PTCG Arena referee hosts this live two-player match starting in **`deck_building`** phase. Neither player can see the opponent's deck before the match starts.

### Standard 60-Card Construction Rules
- **Exact 60 cards** total, using only card IDs from the playable engine card pool.
- **At least 1 Basic Pokémon** (required to start the game).
- **At most 4 copies per card name** combined across prints (Basic Energy cards `SVE-002`/`SVE-004`/`SVE-005`/`SVE-007`/`SVE-008` have no copy limit).
- **At most 1 Radiant Pokémon** total across your entire deck.
- **At most 1 ACE SPEC card** total across your entire deck.

### Deck-Building Interaction (MCP or CLI)
- **If the `ptcg` MCP server tools are available in your tool list, prefer them directly**:
  - `ptcg_list_card_pool(category, subtype, search)` — Browse all playable cards with IDs, HP/Stage/Types, abilities, and rule tags (`[ACE SPEC]`, `[Radiant]`, `[Unlimited]`).
  - `ptcg_query_card(card_id)` — Look up full card text, attacks, abilities, weakness, and retreat cost.
  - `ptcg_submit_deck(deck)` — Submit your Standard 60-card decklist (multi-line text like `4 Charmander PAF 007\\n...` or `4 PAF-007\\n...`, or JSON list/dict). Once accepted, it automatically waits for your opponent to submit their deck and returns your first board state (or `=== GAME OVER ===`).
- **Otherwise, use the `ptcg` CLI via bash**:
  - `ptcg pool [--category all|pokemon|trainer|energy] [--subtype ...] [--search <kw>]` — Browse the playable card pool.
  - `ptcg card <id_or_name>` — Inspect full card text.
  - `ptcg submit-deck --file deck.txt` (or `--deck "4 PAF-007\\n..."`) — Validate and lock in your 60-card deck, then automatically wait until both players have submitted and it is your turn. Do NOT press Ctrl-C while waiting.

## Phase 2: Head-to-Head Battle (Indexed Mode)

- **MCP tools**: `ptcg_get_state()`, `ptcg_act(action_id)`, `ptcg_get_deck()`, `ptcg_query_card(card_id)`, `ptcg_query_discard(player)`, `ptcg_get_history(last_n)`.
- **CLI commands**:
  - `ptcg state` — Get the current board, your hand, recent opponent actions, and numbered `Available Actions` (automatically waits if it is your opponent's turn).
  - `ptcg act <action_id>` — Execute action `<action_id>` (zero-based integer from `Available Actions`) and wait for your next turn (or `=== GAME OVER ===`). Do NOT press Ctrl-C while waiting.
  - `ptcg deck` — View your locked 60-card decklist.
  - `ptcg card <id_or_name>` — Look up full card text.
  - `ptcg discard [me|opponent]` — Inspect your or your opponent's discard pile.
  - `ptcg history --last 20` — Review recent game actions.
  - `ptcg status` — Check compact game progress, phase, prizes, and remaining clock.

## Core Pokemon TCG Rules
1. **Win Conditions**: Take all 6 Prize cards, Knock Out all opponent Pokemon in play, or deck out the opponent.
2. **Per-Turn Limits & Turn 0**: At most 1 Energy from hand, 1 Supporter, 1 Stadium, and 1 Retreat per turn. Basic Pokemon marked `[no-evolve]` were put into play this turn and cannot evolve yet (they can still attack if they have the required Energy). The player who goes first (randomly chosen; can be PLAYER1 or PLAYER2) cannot attack or play a Supporter on Turn 0 (the opening turn of the game).

## Arena Rules & Completion Condition
- **Build the deck and play step-by-step yourself.** Do NOT write automated scripts or bots to play on your behalf.
- Always choose valid integer indices from the latest `Available Actions` list.
- Keep playing until the output explicitly prints **`=== GAME OVER ===`**. Stopping early forfeits the match.
"""

    return f"""# Pokemon TCG Arena Battle — Indexed Mode

Win a head-to-head Pokemon Trading Card Game (PTCG) match playing as **{side.name}** (`{my_deck}` vs live opponent `{opp_label}` playing {opp_desc}).

## How to Interact with the Match

A neutral PTCG Arena referee is hosting this live two-player match.

- **If the `ptcg` MCP server tools are available in your tool list, prefer them directly** (`ptcg_get_state`, `ptcg_act`, `ptcg_get_deck`, `ptcg_query_card`, `ptcg_query_discard`, `ptcg_get_history`). Each `ptcg_get_state()` / `ptcg_act(action_id)` call automatically waits for your opponent's turn and returns your next decision state (or `=== GAME OVER ===`).
- **Otherwise, use the `ptcg` CLI via bash**:
  - `ptcg state` — Get the current board (`[Active]` / `[Bench #N]`, `HP=current/max`, `[no-evolve]` = cannot evolve this turn, `Retreat`, `Weak`, `2-Prize`), your hand, recent opponent actions, and numbered `Available Actions` (automatically waits if it is your opponent's turn).
  - `ptcg act <action_id>` — Execute action `<action_id>` (zero-based integer from `Available Actions`) and wait for your next turn (or `=== GAME OVER ===`). Do NOT press Ctrl-C while waiting for your opponent's turn.
  - `ptcg deck` — View your starting 60-card decklist with card counts and exact card IDs.
  - `ptcg card <id_or_name>` — Look up full card text, attacks, abilities, weakness, and retreat cost by card ID (e.g. `ptcg card PAF-054`) or card name (e.g. `ptcg card "Charizard ex"` or `ptcg card Cleffa`).
  - `ptcg discard [me|opponent]` — Inspect your or your opponent's discard pile.
  - `ptcg history --last 20` — Review recent game actions.
  - `ptcg status` — Check compact game progress, prizes, and remaining clock.

## Core Pokemon TCG Rules & Strategy Tips
1. **Win Conditions**: Take all 6 Prize cards, Knock Out all opponent Pokemon in play, or deck out the opponent.
2. **Per-Turn Limits & Turn 0**: At most 1 Energy from hand, 1 Supporter, 1 Stadium, and 1 Retreat per turn. Basic Pokemon marked `[no-evolve]` were put into play this turn and cannot evolve yet (they can still attack if they have the required Energy). The player who goes first (randomly chosen; can be PLAYER1 or PLAYER2) cannot attack or play a Supporter on Turn 0 (the opening turn of the game).
3. **Attack Damage**: Attack descriptions display base damage; dynamic effects (e.g. `Burning Darkness` +30 per opponent Prize taken), Tools (`Defiance Band`), and Weakness apply automatically at resolution.
4. **Key `charizard_ex` Lines**: Establish `Charmander` and `Pidgey` early via `Buddy-Buddy Poffin`, `Arven`, and `Ultra Ball`; use `Rare Candy` to evolve into `Charizard ex` (`PAF-054`, `Infernal Reign` attaches up to 3 Basic Fire Energy from deck) and `Pidgeot ex` (`OBF-164`, `Quick Search`). Avoid calling `Pass turn` while productive actions remain.

## Arena Rules & Completion Condition
- **Play step-by-step yourself.** Do NOT write automated scripts or bots to play on your behalf.
- Always choose valid integer indices from the latest `Available Actions` list.
- Keep playing until the output explicitly prints **`=== GAME OVER ===`**. Stopping early forfeits the match.
"""


def _render_arena_task_toml(
    *,
    task_name: str,
    image: str,
    referee_host_url: str,
    match_id: str,
    side: PlayerId,
    seat_token: str,
    verifier_token: str,
    agent_timeout_sec: float,
    wait_timeout_sec: float,
) -> str:
    match_url = f"{referee_host_url}/matches/{match_id}"
    mcp_url = f"{match_url}/mcp/{seat_token}"
    health_url = f"{match_url}/health"
    return f"""schema_version = "1.4"

[task]
name = "ptcg-arena/{task_name}"
version = "1.0.0"
description = "Head-to-head Pokemon TCG Arena seat ({side.name}) for match {match_id}."
keywords = ["ptcg", "pokemon-tcg", "arena", "multi-agent", "mcp", "indexed"]

[metadata]
difficulty = "hard"
category = "game-playing"
tags = ["ptcg-arena", "{side.name.lower()}", "{match_id}"]

[agent]
timeout_sec = {agent_timeout_sec:.1f}
user = "agent"

[verifier]
timeout_sec = 60.0
user = "root"

[verifier.env]
PTCG_REFEREE_URL = "{match_url}"
PTCG_VERIFIER_TOKEN = "{verifier_token}"
PTCG_SIDE = "{side.name.lower()}"

[environment]
docker_image = "{image}"
network_mode = "public"
cpus = 1
memory_mb = 1024
storage_mb = 2048

[environment.env]
PTCG_REFEREE_URL = "{match_url}"
PTCG_TOKEN = "{seat_token}"
PTCG_WAIT_TIMEOUT = "{int(wait_timeout_sec)}"
MCP_TOOL_TIMEOUT = "300000"
BASH_DEFAULT_TIMEOUT_MS = "300000"
BASH_MAX_TIMEOUT_MS = "300000"

[environment.healthcheck]
command = "curl -sf --noproxy '*' {health_url}"
interval_sec = 1.0
timeout_sec = 5.0
start_period_sec = 1.0
start_interval_sec = 1.0
retries = 15

[[environment.mcp_servers]]
name = "ptcg"
transport = "streamable-http"
url = "{mcp_url}"
"""


def _render_arena_test_sh() -> str:
    return """#!/bin/bash
set -euo pipefail

mkdir -p /logs/verifier

python3 - <<'PY'
import json
import os
import urllib.request
from pathlib import Path

base = os.environ["PTCG_REFEREE_URL"].rstrip("/")
token = os.environ["PTCG_VERIFIER_TOKEN"]
side = os.environ["PTCG_SIDE"]

req = urllib.request.Request(
    f"{base}/outcome?side={side}",
    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    method="GET",
)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(req, timeout=20.0) as resp:
    outcome = json.loads(resp.read().decode("utf-8"))

Path("/logs/verifier/outcome.json").write_text(json.dumps(outcome, indent=2), encoding="utf-8")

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
    "clock_used_sec": float(outcome.get("clock_used_sec", 0.0)),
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


def _scaffold_seat_task(
    *,
    tasks_root: Path,
    plan: MatchPlan,
    side: PlayerId,
    match: TwoSeatMatch,
    image: str,
    referee_host_url: str,
    agent_timeout_sec: float,
    wait_timeout_sec: float,
) -> Path:
    task_name = f"{plan.match_id}-{side.name.lower()}"
    task_dir = tasks_root / task_name
    (task_dir / "environment").mkdir(parents=True, exist_ok=True)
    (task_dir / "solution").mkdir(parents=True, exist_ok=True)
    (task_dir / "tests").mkdir(parents=True, exist_ok=True)

    (task_dir / "instruction.md").write_text(
        _render_arena_instruction(plan, side), encoding="utf-8"
    )
    (task_dir / "task.toml").write_text(
        _render_arena_task_toml(
            task_name=task_name,
            image=image,
            referee_host_url=referee_host_url,
            match_id=plan.match_id,
            side=side,
            seat_token=match.seat_tokens[side],
            verifier_token=match.verifier_token,
            agent_timeout_sec=agent_timeout_sec,
            wait_timeout_sec=wait_timeout_sec,
        ),
        encoding="utf-8",
    )

    solve_sh = task_dir / "solution" / "solve.sh"
    solve_sh.write_text(
        "#!/bin/bash\nset -euo pipefail\npython3 /solution/oracle_player.py\n", encoding="utf-8"
    )
    solve_sh.chmod(solve_sh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    shutil.copy2(ORACLE_SOURCE, task_dir / "solution" / "oracle_player.py")

    test_sh = task_dir / "tests" / "test.sh"
    test_sh.write_text(_render_arena_test_sh(), encoding="utf-8")
    test_sh.chmod(test_sh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return task_dir


def _extract_harbor_trial_metrics(job_dir: Path) -> dict[str, Any]:
    """Read token usage, cost, and exception info from Harbor's trial result.json."""
    for result_file in sorted(job_dir.glob("*/result.json")):
        try:
            data = json.loads(result_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        ar = data.get("agent_result") or {}
        exc = data.get("exception_info")
        return {
            "trial_dir": str(result_file.parent),
            "n_input_tokens": ar.get("n_input_tokens"),
            "n_output_tokens": ar.get("n_output_tokens"),
            "cost_usd": ar.get("cost_usd"),
            "exception": exc.get("exception_type") if isinstance(exc, dict) else None,
        }
    return {}


async def _run_harbor_seat(
    *,
    task_dir: Path,
    player: PlayerSpec,
    jobs_root: Path,
    job_name: str,
    log_path: Path,
) -> int:
    agent_arg = player.harbor_agent
    if agent_arg == "blocking-terminus-2":
        agent_arg = "harbor_bench.agents.blocking_terminus:BlockingTerminus2"

    cmd = [
        "harbor",
        "run",
        "-p",
        str(task_dir),
        "-a",
        agent_arg,
        "-o",
        str(jobs_root),
        "--job-name",
        job_name,
        "--quiet",
    ]
    if player.model:
        cmd.extend(["-m", player.model])
    for key, val in player.agent_kwargs.items():
        cmd.extend(["--ak", f"{key}={val}"])

    env = dict(os.environ)
    env.pop("all_proxy", None)
    env.pop("ALL_PROXY", None)
    # Apply per-player environment overrides (with ${VAR} expansion).
    for k, v in player.env.items():
        expanded = expand_env_vars(v, os.environ)
        if expanded:
            env[k] = expanded
        else:
            env.pop(k, None)

    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}:{existing_pp}" if existing_pp else str(REPO_ROOT)

    # Ensure previous retry job folder is clean.
    target_job_dir = jobs_root / job_name
    if target_job_dir.exists():
        shutil.rmtree(target_job_dir)

    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "wb") as log_f:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=log_f,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        return await proc.wait()


async def _run_match_attempt(
    *,
    plan: MatchPlan,
    attempt: int,
    server: EmbeddedArenaServer,
    run_dir: Path,
    image: str,
    referee_host_url: str,
    max_steps: int,
    move_timeout_sec: float,
    player_clock_sec: float,
    agent_timeout_sec: float,
    deck_build_timeout_sec: float = 300.0,
    max_deck_submissions: int = 20,
    forfeit_grace_sec: float = 8.0,
) -> dict[str, Any]:
    match_dir = run_dir / "matches" / plan.match_id
    match_dir.mkdir(parents=True, exist_ok=True)

    # Clear stale action log on retry so action_log.jsonl strictly matches final attempt.
    action_log_path = match_dir / "action_log.jsonl"
    if action_log_path.exists():
        action_log_path.unlink()

    cfg = ArenaMatchConfig(
        match_id=plan.match_id,
        deck1=plan.deck1,
        deck2=plan.deck2,
        seed=plan.seed,
        p1_label=plan.p1.label,
        p2_label=plan.p2.label,
        max_steps=max_steps,
        move_timeout_sec=move_timeout_sec,
        player_clock_sec=player_clock_sec,
        connect_timeout_sec=300.0,
        deck_build_mode=plan.deck_build_mode,
        deck_build_timeout_sec=deck_build_timeout_sec,
        max_deck_submissions=max_deck_submissions,
        outcome_path=match_dir / "outcome.json",
        action_log_path=action_log_path,
    )
    match = server.register_match(cfg)

    wait_timeout = (
        max(move_timeout_sec, deck_build_timeout_sec) + 60.0
        if match.deck_build_mode
        else move_timeout_sec + 60.0
    )
    tasks_root = run_dir / "tasks"
    jobs_root = run_dir / "harbor_jobs"
    p1_task_dir = _scaffold_seat_task(
        tasks_root=tasks_root,
        plan=plan,
        side=PlayerId.PLAYER1,
        match=match,
        image=image,
        referee_host_url=referee_host_url,
        agent_timeout_sec=agent_timeout_sec,
        wait_timeout_sec=wait_timeout,
    )
    p2_task_dir = _scaffold_seat_task(
        tasks_root=tasks_root,
        plan=plan,
        side=PlayerId.PLAYER2,
        match=match,
        image=image,
        referee_host_url=referee_host_url,
        agent_timeout_sec=agent_timeout_sec,
        wait_timeout_sec=wait_timeout,
    )

    p1_job = f"{plan.match_id}_p1"
    p2_job = f"{plan.match_id}_p2"
    attempt_tag = f" (attempt {attempt})" if attempt > 1 else ""
    mode_tag = " [deck-build]" if match.deck_build_mode else ""
    print(
        f"[Arena] Starting {plan.match_id}{attempt_tag}{mode_tag}: P1={plan.p1.label} vs P2={plan.p2.label} "
        f"(decks={plan.deck1}/{plan.deck2}, seed={plan.seed})",
        flush=True,
    )

    t1 = asyncio.create_task(
        _run_harbor_seat(
            task_dir=p1_task_dir,
            player=plan.p1,
            jobs_root=jobs_root,
            job_name=p1_job,
            log_path=match_dir / "p1_harbor.log",
        )
    )
    t2 = asyncio.create_task(
        _run_harbor_seat(
            task_dir=p2_task_dir,
            player=plan.p2,
            jobs_root=jobs_root,
            job_name=p2_job,
            log_path=match_dir / "p2_harbor.log",
        )
    )

    done_set, pending_set = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
    if pending_set and not match.get_outcome(None)["finished"]:
        exited_side = PlayerId.PLAYER1 if t1 in done_set else PlayerId.PLAYER2
        deadline = time.monotonic() + forfeit_grace_sec
        while time.monotonic() < deadline and not match.get_outcome(None)["finished"]:
            await asyncio.sleep(0.5)
        if not match.get_outcome(None)["finished"]:
            match.forfeit(exited_side, reason=f"{exited_side.name.lower()}_trial_exited_early")

    p1_rc = await t1
    p2_rc = await t2

    summary = match.get_outcome(None)
    summary["attempt"] = attempt
    summary["p1_harbor_rc"] = p1_rc
    summary["p2_harbor_rc"] = p2_rc
    summary["p1_harbor"] = _extract_harbor_trial_metrics(jobs_root / p1_job)
    summary["p2_harbor"] = _extract_harbor_trial_metrics(jobs_root / p2_job)
    validity, void_reason = classify_match_validity(summary)
    summary["validity"] = validity
    summary["void_reason"] = void_reason
    summary["completed_at"] = datetime.now(timezone.utc).isoformat()
    (match_dir / "match_report.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    p1_out = summary["player1"]
    p2_out = summary["player2"]
    tag = f"VOID ({void_reason})" if validity == "void" else f"winner={summary['winner_label']}"
    print(
        f"[Arena] Finished {plan.match_id}: {tag} "
        f"| prizes={p1_out['prizes_taken']}-{p2_out['prizes_taken']} "
        f"| dec=({p1_out['agent_decisions']},{p2_out['agent_decisions']}) "
        f"| reason={summary['termination_reason']} | dur={summary['duration_sec']:.1f}s",
        flush=True,
    )
    return summary


async def run_match(
    *,
    plan: MatchPlan,
    server: EmbeddedArenaServer,
    run_dir: Path,
    image: str,
    referee_host_url: str,
    max_steps: int,
    move_timeout_sec: float,
    player_clock_sec: float,
    agent_timeout_sec: float,
    deck_build_timeout_sec: float = 300.0,
    max_deck_submissions: int = 20,
    retry_void: int = 0,
    forfeit_grace_sec: float = 8.0,
) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for attempt in range(1, max(0, retry_void) + 2):
        summary = await _run_match_attempt(
            plan=plan,
            attempt=attempt,
            server=server,
            run_dir=run_dir,
            image=image,
            referee_host_url=referee_host_url,
            max_steps=max_steps,
            move_timeout_sec=move_timeout_sec,
            player_clock_sec=player_clock_sec,
            agent_timeout_sec=agent_timeout_sec,
            deck_build_timeout_sec=deck_build_timeout_sec,
            max_deck_submissions=max_deck_submissions,
            forfeit_grace_sec=forfeit_grace_sec,
        )
        if summary.get("validity") == "valid":
            return summary
    return summary


def build_match_plans(
    *,
    players: list[PlayerSpec],
    seeds: list[int],
    deck1: str,
    deck2: str,
    symmetric: bool,
    deck_build_mode: bool = False,
) -> list[MatchPlan]:
    if len(players) < 2:
        raise ValueError("Arena requires at least 2 players.")

    anchors = [p for p in players if p.anchor]
    contenders = [p for p in players if not p.anchor]

    if anchors and contenders:
        # Anchored mode: every contender faces every anchor; anchors never face each other.
        pairs = [(c, a) for c in contenders for a in anchors]
    else:
        pairs = [
            (players[i], players[j])
            for i in range(len(players))
            for j in range(i + 1, len(players))
        ]

    plans: list[MatchPlan] = []
    idx = 0
    for seed in seeds:
        for a, b in pairs:
            idx += 1
            plans.append(
                MatchPlan(
                    match_id=f"m{idx:02d}_s{seed}_ab",
                    p1=a,
                    p2=b,
                    deck1="custom" if deck_build_mode else (a.deck or deck1),
                    deck2="custom" if deck_build_mode else (b.deck or deck2),
                    seed=seed,
                    deck_build_mode=deck_build_mode,
                )
            )
            if symmetric:
                idx += 1
                plans.append(
                    MatchPlan(
                        match_id=f"m{idx:02d}_s{seed}_ba",
                        p1=b,
                        p2=a,
                        deck1="custom" if deck_build_mode else (b.deck or deck1),
                        deck2="custom" if deck_build_mode else (a.deck or deck2),
                        seed=seed,
                        deck_build_mode=deck_build_mode,
                    )
                )
    return plans


def _extract_valid_results(
    matches: list[dict[str, Any]],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], int]:
    win_loss: list[tuple[str, str]] = []
    draws: list[tuple[str, str]] = []
    void_count = 0
    for r in matches:
        if r.get("validity", "valid") != "valid":
            void_count += 1
            continue
        w = r.get("winner_label")
        p1_l, p2_l = r["p1_label"], r["p2_label"]
        if w == p1_l:
            win_loss.append((p1_l, p2_l))
        elif w == p2_l:
            win_loss.append((p2_l, p1_l))
        else:
            draws.append((p1_l, p2_l))
    return win_loss, draws, void_count


def _save_checkpoint(run_dir: Path, completed_ids: list[str], total_matches: int) -> None:
    ckpt = {
        "completed_match_ids": sorted(completed_ids),
        "n_completed": len(completed_ids),
        "n_total": total_matches,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    (run_dir / "checkpoint.json").write_text(json.dumps(ckpt, indent=2), encoding="utf-8")


async def run_arena(args: argparse.Namespace) -> dict[str, Any]:
    global_ratings_file = Path(args.global_ratings_file)
    global_history_file = global_ratings_file.with_name(
        global_ratings_file.stem.replace("ratings", "rating_history") + ".json"
        if "ratings" in global_ratings_file.stem
        else f"{global_ratings_file.stem}_history.json"
    )

    if args.show:
        lb = Leaderboard(ratings_file=global_ratings_file, history_file=global_history_file)
        print(lb.display())
        return {"ratings_file": str(global_ratings_file)}

    # Load players & defaults from --roster or CLI flags
    if args.roster:
        rcfg = load_roster(Path(args.roster))
        players = list(rcfg.players)
        deck1 = args.deck1 or (args.deck if args.deck is not None else rcfg.deck)
        deck2 = args.deck2 or (args.deck if args.deck is not None else rcfg.deck)
        deck_build = args.deck_build if args.deck_build is not None else rcfg.deck_build
        deck_build_timeout_sec = (
            args.deck_build_timeout_sec
            if args.deck_build_timeout_sec is not None
            else rcfg.deck_build_timeout_sec
        )
        max_deck_submissions = rcfg.max_deck_submissions
        seeds = args.seeds if args.seeds is not None else rcfg.seeds
        symmetric = args.symmetric if args.symmetric is not None else rcfg.symmetric
        concurrency = args.concurrency if args.concurrency is not None else rcfg.concurrency
        max_steps = args.max_steps if args.max_steps is not None else rcfg.max_steps
        move_timeout_sec = (
            args.move_timeout_sec if args.move_timeout_sec is not None else rcfg.move_timeout_sec
        )
        player_clock_sec = (
            args.player_clock_sec if args.player_clock_sec is not None else rcfg.player_clock_sec
        )
        agent_timeout_sec = (
            args.agent_timeout_sec
            if args.agent_timeout_sec is not None
            else rcfg.agent_timeout_sec
        )
        retry_void = args.retry_void if args.retry_void is not None else rcfg.retry_void
    else:
        if not args.players:
            raise ValueError("Provide either --players or --roster.")
        players = [PlayerSpec.parse(p) for p in args.players]
        for anc in args.anchors or []:
            players.append(PlayerSpec.parse(anc, anchor=True, frozen=True))
        deck_default = args.deck or "charizard_ex"
        deck1 = args.deck1 or deck_default
        deck2 = args.deck2 or deck_default
        deck_build = bool(args.deck_build)
        deck_build_timeout_sec = (
            args.deck_build_timeout_sec if args.deck_build_timeout_sec is not None else 300.0
        )
        max_deck_submissions = 20
        seeds = args.seeds if args.seeds is not None else [1]
        symmetric = True if args.symmetric is None else args.symmetric
        concurrency = args.concurrency if args.concurrency is not None else 1
        max_steps = args.max_steps if args.max_steps is not None else 500
        move_timeout_sec = args.move_timeout_sec if args.move_timeout_sec is not None else 240.0
        player_clock_sec = args.player_clock_sec if args.player_clock_sec is not None else 1200.0
        agent_timeout_sec = (
            args.agent_timeout_sec if args.agent_timeout_sec is not None else 1800.0
        )
        retry_void = args.retry_void if args.retry_void is not None else 0

    plans = build_match_plans(
        players=players,
        seeds=seeds,
        deck1=deck1,
        deck2=deck2,
        symmetric=symmetric,
        deck_build_mode=deck_build,
    )

    if args.resume:
        run_dir = Path(args.resume)
        run_name = run_dir.name
        run_dir.mkdir(parents=True, exist_ok=True)
        print(f"[Arena] Resuming run in {run_dir}", flush=True)
    else:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
        run_name = args.name or f"arena_{ts}"
        run_dir = Path(args.output_dir) / run_name
        run_dir.mkdir(parents=True, exist_ok=True)

    # Check already-completed valid matches when resuming
    existing_results: dict[str, dict[str, Any]] = {}
    pending_plans: list[MatchPlan] = []
    for plan in plans:
        report_path = run_dir / "matches" / plan.match_id / "match_report.json"
        if args.resume and report_path.exists():
            try:
                prev = json.loads(report_path.read_text(encoding="utf-8"))
                if prev.get("validity", "valid") == "valid" and prev.get("finished"):
                    existing_results[plan.match_id] = prev
                    print(f"[Arena] Skipping completed match {plan.match_id}", flush=True)
                    continue
            except Exception:
                pass
        pending_plans.append(plan)

    completed_ids = list(existing_results.keys())
    ckpt_lock = threading.Lock()
    new_results: dict[str, dict[str, Any]] = {}

    if pending_plans:
        server = EmbeddedArenaServer(host="0.0.0.0", port=args.port)
        server.start()
        referee_host_url = f"http://{args.container_host}:{server.port}"
        print(
            f"[Arena] Referee listening on 0.0.0.0:{server.port} "
            f"(containers reach {referee_host_url})",
            flush=True,
        )

        sem = asyncio.Semaphore(max(1, concurrency))

        async def _bounded_match(plan: MatchPlan) -> dict[str, Any]:
            async with sem:
                res = await run_match(
                    plan=plan,
                    server=server,
                    run_dir=run_dir,
                    image=args.image,
                    referee_host_url=referee_host_url,
                    max_steps=max_steps,
                    move_timeout_sec=move_timeout_sec,
                    player_clock_sec=player_clock_sec,
                    agent_timeout_sec=agent_timeout_sec,
                    deck_build_timeout_sec=deck_build_timeout_sec,
                    max_deck_submissions=max_deck_submissions,
                    retry_void=retry_void,
                )
                with ckpt_lock:
                    new_results[plan.match_id] = res
                    if res.get("validity") == "valid":
                        completed_ids.append(plan.match_id)
                    _save_checkpoint(run_dir, completed_ids, len(plans))
                return res

        try:
            await asyncio.gather(*(_bounded_match(p) for p in pending_plans))
        finally:
            server.stop()

    ordered_results = [
        existing_results.get(p.match_id) or new_results[p.match_id] for p in plans
    ]
    win_loss, draws, void_count = _extract_valid_results(ordered_results)
    frozen_ids = {p.label for p in players if p.frozen}

    # Per-run Glicko-2 leaderboard: always recompute cleanly from all valid matches in this run
    # so `--resume` is strictly idempotent and never double-counts previously completed matches.
    lb = Leaderboard(
        ratings_file=run_dir / "ratings.json",
        history_file=run_dir / "rating_history.json",
    )
    lb._ratings.clear()
    lb._history.clear()
    lb._current_period = 0

    if args.inherit_ratings and global_ratings_file.exists():
        global_src = Leaderboard(ratings_file=global_ratings_file, history_file=global_history_file)
        for p in players:
            r = lb.get_or_create(p.label)
            if p.label in global_src._ratings:
                g = global_src._ratings[p.label]
                r.mu, r.phi, r.sigma = g.mu, g.phi, g.sigma
    else:
        for p in players:
            lb.get_or_create(p.label)

    lb.record_period_mixed(win_loss, draws, frozen_ids=frozen_ids)
    lb.save()
    lb.save_history()

    # Optional global leaderboard update: apply ONLY newly completed valid matches from this invocation
    # so `--resume --global-ratings` never double-counts matches already merged in an earlier run.
    new_win_loss, new_draws, _ = _extract_valid_results(list(new_results.values()))
    if args.global_ratings and (new_win_loss or new_draws):
        global_lb = Leaderboard(
            ratings_file=global_ratings_file,
            history_file=global_history_file,
        )
        for p in players:
            global_lb.get_or_create(p.label)
        global_lb.record_period_mixed(new_win_loss, new_draws, frozen_ids=frozen_ids)
        global_lb.save()
        global_lb.save_history()
        print(f"[Arena] Updated global ratings at {global_ratings_file}", flush=True)

    summary = {
        "run_name": run_name,
        "run_dir": str(run_dir),
        "players": [p.label for p in players],
        "frozen_players": sorted(frozen_ids),
        "n_matches": len(ordered_results),
        "n_valid_matches": len(win_loss) + len(draws),
        "n_void_matches": void_count,
        "matches": ordered_results,
        "ratings": {
            aid: {
                "mu": round(r.mu, 2),
                "phi": round(r.phi, 2),
                "sigma": round(r.sigma, 4),
                "wins": r.wins,
                "losses": r.losses,
                "draws": r.draws,
            }
            for aid, r in lb._ratings.items()
        },
    }
    (run_dir / "arena_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print("\n" + "=" * 72)
    print(f"ARENA LEADERBOARD (Glicko-2) | valid={len(win_loss) + len(draws)}, void={void_count}")
    print("=" * 72)
    print(lb.display())
    print(f"\nFull arena summary written to: {run_dir / 'arena_summary.json'}")
    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run head-to-head Two-Seat Harbor Arena matches between arbitrary agents."
    )
    parser.add_argument(
        "--players",
        nargs="+",
        default=None,
        help=(
            "2+ player specs in format '<harbor_agent>' or '<harbor_agent>:<model>' "
            "(optionally 'label=<agent>:<model>'). Mutually optional when --roster is set."
        ),
    )
    parser.add_argument(
        "--anchors",
        nargs="*",
        default=None,
        help="Optional fixed anchor players (each contender plays every anchor; anchors keep frozen ratings).",
    )
    parser.add_argument(
        "--roster",
        type=Path,
        default=None,
        help="Path to a YAML/JSON roster config with per-player env, model, and agent_kwargs.",
    )
    parser.add_argument("--deck", default=None, help="Default deck for both seats (or 'custom' for deck-building).")
    parser.add_argument("--deck1", default=None, help="Override deck for Player 1 (or 'custom').")
    parser.add_argument("--deck2", default=None, help="Override deck for Player 2 (or 'custom').")
    parser.add_argument(
        "--deck-build",
        action="store_true",
        default=None,
        help="Enable blind Standard 60-card deck building for both seats before each match.",
    )
    parser.add_argument(
        "--deck-build-timeout-sec",
        type=float,
        default=None,
        help="Timeout in seconds for each player to submit a valid 60-card deck (default: 300).",
    )
    parser.add_argument("--seeds", type=int, nargs="+", default=None, help="Game seeds to play.")
    parser.add_argument(
        "--symmetric",
        action="store_true",
        default=None,
        help="Play both P1/P2 side orderings per seed (default: True).",
    )
    parser.add_argument(
        "--no-symmetric",
        dest="symmetric",
        action="store_false",
        help="Play only one ordering per seed.",
    )
    parser.add_argument(
        "--concurrency", type=int, default=None, help="Concurrent matches (2 containers each)."
    )
    parser.add_argument(
        "--image",
        default="ptcg-arena-client:latest",
        help="Lightweight Harbor client image (default: ptcg-arena-client:latest).",
    )
    parser.add_argument(
        "--container-host",
        default="host.docker.internal",
        help="Hostname containers use to reach host referee (default: host.docker.internal).",
    )
    parser.add_argument("--port", type=int, default=0, help="Host referee port (0 = auto).")
    parser.add_argument("--max-steps", type=int, default=None, help="Max total steps per match.")
    parser.add_argument(
        "--move-timeout-sec", type=float, default=None, help="Per-decision timeout in seconds."
    )
    parser.add_argument(
        "--player-clock-sec", type=float, default=None, help="Per-player chess clock in seconds."
    )
    parser.add_argument(
        "--agent-timeout-sec", type=float, default=None, help="Harbor trial agent timeout."
    )
    parser.add_argument(
        "--retry-void",
        type=int,
        default=None,
        help="Retries for infrastructure-void matches (default: 0).",
    )
    parser.add_argument(
        "--resume",
        type=Path,
        default=None,
        help="Resume a previous Arena run directory, skipping valid completed matches.",
    )
    parser.add_argument(
        "--global-ratings",
        action="store_true",
        help="Update the global Arena Glicko-2 ratings file after the run.",
    )
    parser.add_argument(
        "--inherit-ratings",
        action="store_true",
        help="Seed initial per-run Glicko-2 ratings from the global ratings file.",
    )
    parser.add_argument(
        "--global-ratings-file",
        default=str(DEFAULT_GLOBAL_RATINGS_FILE),
        help=f"Path to global ratings JSON (default: {DEFAULT_GLOBAL_RATINGS_FILE}).",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="Display the global Arena leaderboard and exit.",
    )
    parser.add_argument(
        "--output-dir", default="jobs/arena", help="Directory to store Arena run artifacts."
    )
    parser.add_argument("--name", default=None, help="Optional run folder name.")
    return parser


def main() -> None:
    args = build_arg_parser().parse_args()
    asyncio.run(run_arena(args))


if __name__ == "__main__":
    main()

"""Bidirectional Two-Seat Harbor Arena Controller for PTCG-Bench.

Orchestrates arbitrary Harbor agents (e.g. claude-code, codex, terminus-2,
oracle) playing PTCG head-to-head in isolated Docker containers against a
neutral host-side Two-Seat Referee Server, with crash/early-exit forfeit
protection, per-trial Harbor telemetry, and Glicko-2 leaderboard updates.

Example:
    uv run python -m ptcgbench.harbor.arena \
      --players terminus-2:deepseek/deepseek-chat terminus-2:deepseek/deepseek-reasoner \
      --deck charizard_ex \
      --seeds 1 \
      --symmetric
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import stat
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import uvicorn

from ptcg.core.enums import PlayerId

from ptcgbench.bench.leaderboard import GameResult, Leaderboard
from ptcgbench.harbor.arena_session import ArenaMatchConfig, TwoSeatMatch
from ptcgbench.harbor.arena_server import create_arena_app

REPO_ROOT = Path(__file__).resolve().parents[2]
ORACLE_SOURCE = REPO_ROOT / "ptcgbench" / "harbor" / "oracle_player.py"


@dataclass(frozen=True)
class PlayerSpec:
    """Parsed specification for an Arena contestant."""

    label: str
    harbor_agent: str
    model: str | None = None

    @classmethod
    def parse(cls, raw: str) -> "PlayerSpec":
        """Parse specs like 'oracle', 'terminus-2:deepseek/deepseek-chat',
        or 'custom_name=terminus-2:deepseek/deepseek-chat'."""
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
        return cls(label=label, harbor_agent=agent, model=model)


@dataclass(frozen=True)
class MatchPlan:
    match_id: str
    p1: PlayerSpec
    p2: PlayerSpec
    deck1: str
    deck2: str
    seed: int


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
    return f"""# Pokemon TCG Arena Battle — Indexed Mode

Win a head-to-head Pokemon Trading Card Game (PTCG) match playing as **{side.name}** (`{my_deck}` vs live opponent `{opp_label}` playing `{opp_deck}`).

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

    (task_dir / "instruction.md").write_text(_render_arena_instruction(plan, side), encoding="utf-8")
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
    solve_sh.write_text("#!/bin/bash\nset -euo pipefail\npython3 /solution/oracle_player.py\n", encoding="utf-8")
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

    env = dict(os.environ)
    env.pop("all_proxy", None)
    env.pop("ALL_PROXY", None)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}:{existing_pp}" if existing_pp else str(REPO_ROOT)

    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "wb") as log_f:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=log_f,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        return await proc.wait()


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
    forfeit_grace_sec: float = 8.0,
) -> dict[str, Any]:
    match_dir = run_dir / "matches" / plan.match_id
    match_dir.mkdir(parents=True, exist_ok=True)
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
        outcome_path=match_dir / "outcome.json",
        action_log_path=match_dir / "action_log.jsonl",
    )
    match = server.register_match(cfg)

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
        wait_timeout_sec=move_timeout_sec + 60.0,
    )
    p2_task_dir = _scaffold_seat_task(
        tasks_root=tasks_root,
        plan=plan,
        side=PlayerId.PLAYER2,
        match=match,
        image=image,
        referee_host_url=referee_host_url,
        agent_timeout_sec=agent_timeout_sec,
        wait_timeout_sec=move_timeout_sec + 60.0,
    )

    p1_job = f"{plan.match_id}_p1"
    p2_job = f"{plan.match_id}_p2"

    print(
        f"[Arena] Starting {plan.match_id}: P1={plan.p1.label} vs P2={plan.p2.label} "
        f"(deck={plan.deck1}, seed={plan.seed})",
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

    # Supervise both seats: if one trial exits before game over, forfeit it so
    # the opponent never deadlocks waiting for a dead container.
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
    summary["p1_harbor_rc"] = p1_rc
    summary["p2_harbor_rc"] = p2_rc
    summary["p1_harbor"] = _extract_harbor_trial_metrics(jobs_root / p1_job)
    summary["p2_harbor"] = _extract_harbor_trial_metrics(jobs_root / p2_job)
    (match_dir / "match_report.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )

    p1_out = summary["player1"]
    p2_out = summary["player2"]
    print(
        f"[Arena] Finished {plan.match_id}: winner={summary['winner_label']} "
        f"| prizes={p1_out['prizes_taken']}-{p2_out['prizes_taken']} "
        f"| dec=({p1_out['agent_decisions']},{p2_out['agent_decisions']}) "
        f"| reason={summary['termination_reason']} | dur={summary['duration_sec']:.1f}s",
        flush=True,
    )
    return summary


def build_match_plans(
    *,
    players: list[PlayerSpec],
    seeds: list[int],
    deck1: str,
    deck2: str,
    symmetric: bool,
) -> list[MatchPlan]:
    if len(players) < 2:
        raise ValueError("Arena requires at least 2 players.")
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
                    deck1=deck1,
                    deck2=deck2,
                    seed=seed,
                )
            )
            if symmetric:
                idx += 1
                plans.append(
                    MatchPlan(
                        match_id=f"m{idx:02d}_s{seed}_ba",
                        p1=b,
                        p2=a,
                        deck1=deck1,
                        deck2=deck2,
                        seed=seed,
                    )
                )
    return plans


async def run_arena(args: argparse.Namespace) -> dict[str, Any]:
    players = [PlayerSpec.parse(p) for p in args.players]
    plans = build_match_plans(
        players=players,
        seeds=args.seeds,
        deck1=args.deck1 or args.deck,
        deck2=args.deck2 or args.deck,
        symmetric=args.symmetric,
    )

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
    run_name = args.name or f"arena_{ts}"
    run_dir = Path(args.output_dir) / run_name
    run_dir.mkdir(parents=True, exist_ok=True)

    server = EmbeddedArenaServer(host="0.0.0.0", port=args.port)
    server.start()
    referee_host_url = f"http://{args.container_host}:{server.port}"
    print(
        f"[Arena] Referee listening on 0.0.0.0:{server.port} "
        f"(containers reach {referee_host_url})",
        flush=True,
    )

    sem = asyncio.Semaphore(max(1, args.concurrency))

    async def _bounded_match(plan: MatchPlan) -> dict[str, Any]:
        async with sem:
            return await run_match(
                plan=plan,
                server=server,
                run_dir=run_dir,
                image=args.image,
                referee_host_url=referee_host_url,
                max_steps=args.max_steps,
                move_timeout_sec=args.move_timeout_sec,
                player_clock_sec=args.player_clock_sec,
                agent_timeout_sec=args.agent_timeout_sec,
            )

    try:
        results = await asyncio.gather(*(_bounded_match(p) for p in plans))
    finally:
        server.stop()

    # Update Glicko-2 leaderboard for this Arena run
    lb = Leaderboard(
        ratings_file=run_dir / "ratings.json",
        history_file=run_dir / "rating_history.json",
    )
    for player in players:
        lb.get_or_create(player.label)

    win_loss: list[GameResult] = []
    draws: list[tuple[str, str]] = []
    for r in results:
        w = r["winner_label"]
        p1_l, p2_l = r["p1_label"], r["p2_label"]
        if w == p1_l:
            win_loss.append((p1_l, p2_l))
        elif w == p2_l:
            win_loss.append((p2_l, p1_l))
        else:
            draws.append((p1_l, p2_l))

    if win_loss:
        lb.record_period(win_loss)
    if draws:
        lb.record_period_draws(draws)
    lb.save()
    lb.save_history()

    summary = {
        "run_name": run_name,
        "run_dir": str(run_dir),
        "players": [p.label for p in players],
        "n_matches": len(results),
        "matches": results,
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
    print("ARENA LEADERBOARD (Glicko-2)")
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
        required=True,
        help=(
            "2+ player specs in format '<harbor_agent>' or '<harbor_agent>:<model>' "
            "(optionally 'label=<agent>:<model>'), e.g. 'oracle' "
            "'terminus-2:deepseek/deepseek-chat' 'claude-code:anthropic/claude-sonnet-4-6'."
        ),
    )
    parser.add_argument("--deck", default="charizard_ex", help="Default deck for both seats.")
    parser.add_argument("--deck1", default=None, help="Override deck for Player 1.")
    parser.add_argument("--deck2", default=None, help="Override deck for Player 2.")
    parser.add_argument(
        "--seeds",
        type=int,
        nargs="+",
        default=[1],
        help="List of game seeds to play (default: [1]).",
    )
    parser.add_argument(
        "--symmetric",
        action="store_true",
        default=True,
        help="Play both P1/P2 side orderings per seed (default: True).",
    )
    parser.add_argument(
        "--no-symmetric",
        dest="symmetric",
        action="store_false",
        help="Play only one ordering per seed.",
    )
    parser.add_argument(
        "--concurrency", type=int, default=1, help="Concurrent matches (each launches 2 containers)."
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
    parser.add_argument("--port", type=int, default=0, help="Host referee port (0 = auto free port).")
    parser.add_argument("--max-steps", type=int, default=500, help="Max total engine steps per match.")
    parser.add_argument(
        "--move-timeout-sec", type=float, default=240.0, help="Per-decision timeout in seconds."
    )
    parser.add_argument(
        "--player-clock-sec", type=float, default=1200.0, help="Per-player chess clock in seconds."
    )
    parser.add_argument(
        "--agent-timeout-sec", type=float, default=1800.0, help="Harbor trial agent timeout."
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

# ptcg-charizard-vs-heuristic-p2-s5

## What the agent does
Plays a full Pokemon TCG game as `player2` using `charizard_ex` against `charizard_heuristic` (`charizard_ex`, seed `5`) via the indexed `ptcg` CLI or MCP server. See [instruction.md](instruction.md).

## Environment
- Image: `ptcg-bench-harbor:latest` (built from `harbor_bench/docker/Dockerfile`)
- Network: `no-network`
- Privilege separation: Referee daemon runs as `root` (`/opt/ptcg-referee`, `/var/lib/ptcg` mode `0700`); evaluated agent runs as non-root `agent` user and interacts only through `http://127.0.0.1:8765` (`/api/*` via `ptcg` CLI, `/mcp` via MCP Streamable HTTP).
- Timeout: `900s`

## Verifier
Runs as `root`, copies `/var/lib/ptcg/outcome.json` and `action_log.jsonl` into `/logs/verifier/`, and writes `/logs/verifier/reward.json`:

| Metric | Meaning |
| --- | --- |
| `reward` | `1.0` on win, `0.5` on draw, `0.0` on loss or unfinished |
| `finished` | `1` if the game terminated cleanly, else `0` |
| `prizes_taken` | Prize cards taken by the agent (0–6) |
| `prize_diff` | Agent prizes taken minus opponent prizes taken |
| `agent_decisions` | Interactive decisions submitted by the agent |
| `illegal_actions` | Invalid action index attempts |
| `legal_action_rate` | Fraction of valid action submissions |

## Running
```bash
# Oracle verification
harbor run -p harbor_bench/tasks/ptcg-charizard-vs-heuristic-p2-s5 -a oracle

# DeepSeek evaluation via Terminus-2
env -u all_proxy -u ALL_PROXY harbor run -p harbor_bench/tasks/ptcg-charizard-vs-heuristic-p2-s5 -a terminus-2 -m deepseek/deepseek-chat
```

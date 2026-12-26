# ptcg-deckbuild-vs-heuristic-p2-s5

## What the agent does
Builds a custom Standard 60-card deck from the engine card pool, then plays a full Pokemon TCG game as `player2` against `charizard_heuristic` (seed `5`) via the indexed `ptcg` CLI or MCP server. See [instruction.md](instruction.md).

## Environment
- Image: `ptcg-bench-harbor:latest` (built from `harbor_bench/docker/Dockerfile`)
- Privilege separation: Referee daemon runs as `root` (`/opt/ptcg-referee`, `/var/lib/ptcg` mode `0700`); evaluated agent runs as non-root `agent` user and interacts only through `http://127.0.0.1:8765` (`/api/*` via `ptcg` CLI, `/mcp` via MCP Streamable HTTP).
- Timeout: `1500s`

## Verifier
Runs as `root`, copies `/var/lib/ptcg/outcome.json`, `action_log.jsonl`, and (in deck-building mode) `agent_deck.txt` into `/logs/verifier/`, and writes `/logs/verifier/reward.json`.

## Running
```bash
# Oracle verification
harbor run -p harbor_bench/tasks_deck_build/ptcg-deckbuild-vs-heuristic-p2-s5 -a oracle

# DeepSeek evaluation via Terminus-2
env -u all_proxy -u ALL_PROXY harbor run -p harbor_bench/tasks_deck_build/ptcg-deckbuild-vs-heuristic-p2-s5 -a terminus-2 -m deepseek/deepseek-chat
```

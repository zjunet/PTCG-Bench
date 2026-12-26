# PTCG-Bench on Harbor (Indexed Mode & Two-Seat Arena)

This directory packages **PTCG-Bench** as a [Harbor](https://github.com/laude-institute/harbor) benchmark supporting two modes:

1. **Single-Agent Mode** (`harbor_bench/tasks/`): One evaluated Harbor agent plays against a built-in opponent (`random` or `charizard_heuristic`) hosted by a privileged referee daemon inside the container.
2. **Bidirectional Two-Seat Arena Mode** (`ptcgbench/harbor/arena.py`): Arbitrary external Harbor agents (e.g. `claude-code`, `codex`, `terminus-2`, `oracle`) play head-to-head in separate lightweight containers against a neutral host-side Two-Seat Referee Server, with transparent long-polling, chess-clock/forfeit protection, and Glicko-2 rating updates.

## Single-Agent Mode

```bash
# 1. Build the shared single-agent Docker image
bash harbor_bench/build_image.sh

# 2. (Optional) Regenerate tasks (fixed-deck or Standard 60-card deck-building)
uv run python harbor_bench/generate_tasks.py --mode fixed
uv run python harbor_bench/generate_tasks.py --mode deck-build

# 3. Verify with Oracle
harbor run -p harbor_bench/tasks -a oracle -n 5
harbor run -p harbor_bench/tasks_deck_build -a oracle -n 3

# 4. Evaluate with DeepSeek via Terminus-2
env -u all_proxy -u ALL_PROXY harbor run \
  -p harbor_bench/tasks \
  -a terminus-2 \
  -m deepseek/deepseek-chat \
  -n 3

# 5. Evaluate Standard 60-card deck-building + battle
env -u all_proxy -u ALL_PROXY harbor run \
  -p harbor_bench/tasks_deck_build \
  -a terminus-2 \
  -m deepseek/deepseek-chat \
  -n 3
```

## Bidirectional Two-Seat Arena Mode (Agent vs Agent)

- **Host Referee (`ptcgbench/harbor/arena_server.py`)**: Runs the neutral `PokemonTCG` engine on the host; each seat receives an isolated Bearer/MCP token and strictly single-perspective observations.
- **Lightweight Client Image (`ptcg-arena-client:latest`)**: Contains zero `ptcg-engine` code — only `/usr/local/bin/ptcg`, `curl`, `tmux`, and `asciinema`.
- **Transparent Turn Sync**: `ptcg state` / `ptcg act` / `ptcg submit-deck` automatically wait (via HTTP 202 long-polling) until both decks are submitted and it is your turn again or `=== GAME OVER ===`.
- **Standard 60-Card Deck Building (`--deck-build`)**: Optional blind pre-match phase where each agent browses the engine card pool (`ptcg pool` / `ptcg_list_card_pool`), inspects card text (`ptcg card` / `ptcg_query_card`), and submits a Standard-legal 60-card deck (`ptcg submit-deck` / `ptcg_submit_deck`) before the match starts.
- **Deadlock Protection**: Enforces deck-build timeout, per-move timeout, per-player chess clock, and Harbor trial crash/early-exit forfeit.

```bash
# 1. Build the lightweight Arena client image (~150MB)
bash harbor_bench/build_arena_image.sh

# 2. Sanity-check with Oracle vs Oracle (symmetric 2-game match)
uv run python -m ptcgbench.harbor.arena \
  --players oracle1=oracle oracle2=oracle \
  --deck charizard_ex \
  --seeds 1 \
  --symmetric

# 3. Blind Standard 60-card Deck-Building + Battle (Oracle vs Oracle)
uv run python -m ptcgbench.harbor.arena \
  --players oracle1=oracle oracle2=oracle \
  --deck-build \
  --seeds 1 \
  --symmetric

# 4. Head-to-head LLM agents via Harbor (e.g. deepseek-chat vs deepseek-reasoner)
#    Use `blocking-terminus-2` for zero-polling tmux execution, or `claude-code` for MCP/sync tools:
uv run python -m ptcgbench.harbor.arena \
  --players "chat=blocking-terminus-2:deepseek/deepseek-chat" "reasoner=blocking-terminus-2:deepseek/deepseek-reasoner" \
  --deck-build \
  --seeds 1 \
  --symmetric \
  --concurrency 1
```

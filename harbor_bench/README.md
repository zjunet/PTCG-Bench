# PTCG-Bench on Harbor (Indexed Mode)

This directory packages **PTCG-Bench** as a [Harbor](https://github.com/laude-institute/harbor) benchmark dataset using the **indexed Referee Daemon + MCP / lightweight CLI** architecture.

## Architecture

- **Referee Daemon (`ptcgbench/harbor/referee_server.py`)** runs as `root` inside the container (`127.0.0.1:8765`) with source code, card cache, engine state, and `/var/lib/ptcg/outcome.json` protected under `0700` directories.
- **Evaluated Agent** runs as non-root user `agent` (all game dependencies and card cache are bundled offline in the image) and interacts strictly via:
  - **Lightweight CLI (`/usr/local/bin/ptcg`)** — stdlib-only client (`ptcg state`, `ptcg act <id>`, `ptcg card <id>`, `ptcg discard [me|opponent]`, `ptcg history`, `ptcg status`).
  - **MCP Streamable HTTP (`http://127.0.0.1:8765/mcp`)** — registered in `task.toml` via `[[environment.mcp_servers]]` (`ptcg_get_state`, `ptcg_act`, `ptcg_query_card`, `ptcg_query_discard`, `ptcg_get_history`).
- **Auto-advance**: Each `act(action_id)` executes the chosen action, automatically advances opponent turns, hidden prompts (e.g. blind prize picks), and forced single-action steps, then returns the next interactive state (or `=== GAME OVER ===`).
- **Verifier (`tests/test.sh`)** runs as `root`, copies `/var/lib/ptcg/outcome.json` and `action_log.jsonl` into `/logs/verifier/`, and writes numeric metrics to `/logs/verifier/reward.json`.

## Quick Start

1. Build the shared Docker image once:
   ```bash
   bash harbor_bench/build_image.sh
   ```
2. (Optional) Regenerate task directories:
   ```bash
   uv run python harbor_bench/generate_tasks.py
   ```
3. Sanity-check with Harbor's Oracle agent:
   ```bash
   harbor run -p harbor_bench/tasks/ptcg-charizard-vs-random-p1-s1 -a oracle
   ```
4. Evaluate with DeepSeek via `terminus-2`:
   ```bash
   # Single game
   harbor run -p harbor_bench/tasks/ptcg-charizard-vs-random-p1-s1 -a terminus-2 -m deepseek/deepseek-chat

   # Full dataset directory (concurrent)
   harbor run -p harbor_bench/tasks -a terminus-2 -m deepseek/deepseek-chat -n 2
   ```
   *(If your shell exports a `socks5://` `all_proxy` without `socksio` in Harbor's venv, prefix with `env -u all_proxy -u ALL_PROXY`.)*

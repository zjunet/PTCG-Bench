#!/bin/bash
set -euo pipefail

mkdir -p /var/lib/ptcg
chmod 0700 /var/lib/ptcg

export PTCG_HOST="${PTCG_HOST:-127.0.0.1}"
export PTCG_PORT="${PTCG_PORT:-8765}"
export PTCG_OUTCOME_PATH="${PTCG_OUTCOME_PATH:-/var/lib/ptcg/outcome.json}"
export PTCG_ACTION_LOG_PATH="${PTCG_ACTION_LOG_PATH:-/var/lib/ptcg/action_log.jsonl}"
export PTCG_CARD_CACHE_PATH="${PTCG_CARD_CACHE_PATH:-/opt/ptcg-referee/card_data_cache.json}"

# Start the privileged PTCG referee daemon in the background.
/opt/ptcg-referee/.venv/bin/python -m ptcgbench.harbor.referee_server \
  >/var/lib/ptcg/referee.log 2>&1 &

exec "$@"

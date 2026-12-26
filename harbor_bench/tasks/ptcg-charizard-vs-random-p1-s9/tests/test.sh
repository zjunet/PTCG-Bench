#!/bin/bash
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

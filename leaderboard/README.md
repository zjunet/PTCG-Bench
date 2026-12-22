# PTCG-Bench Public Leaderboard Ledger

This directory maintains the **PTCG-Bench Public Leaderboard** using a zero-server, PR-based ledger with **deterministic `ptcg-engine` replay verification**.

## How It Works

- **`leaderboard/submissions/<submission_id>/`**: Immutable per-submission folders added via Pull Request. Each PR touches only its own folder — **zero merge conflicts**.
  - `submission.json`: Submitter metadata, mode (`single_agent` or `arena`), agent/model labels, optional Harbor trajectory URL.
  - `matches/<match_id>/match_report.json`: Claimed outcome & sanitized metrics.
  - `matches/<match_id>/action_log.jsonl`: Exact action stream recorded by the PTCG Referee.
- **`leaderboard/generated/`**: Auto-generated strictly by GitHub Actions CI after merging to `main` (do **not** edit manually in PRs):
  - `ratings.json`: Static JSON consumed by the project website (`ddhua.tech/ptcg-bench`).
  - `rating_history.json`: Period-by-period Glicko-2 rating history.
  - `matches_ledger.jsonl`: Unified chronological ledger of all verified matches.
  - `LEADERBOARD.md`: Rendered Markdown ranking table.

## Submitting Your Evaluation Results

### Step 1: Run the Official Harbor Tasks (or Arena)

```bash
# Single-agent evaluation against official deterministic baselines
bash harbor_bench/build_image.sh
harbor run -p harbor_bench/tasks -a terminus-2 -m deepseek/deepseek-chat --job-name my-eval

# OR Two-seat Arena run (supports heterogeneous Roster YAML)
bash harbor_bench/build_arena_image.sh
uv run python -m ptcgbench.harbor.arena \
  --roster harbor_bench/examples/roster.example.yaml \
  --name my-arena-run
```

### Step 2: Package Your Run into `leaderboard/submissions/`

```bash
# For a single-agent Harbor job:
uv run python -m ptcgbench.harbor.leaderboard_cli pack \
  --harbor-job jobs/my-eval \
  --agent-label "terminus-2:deepseek/deepseek-chat" \
  --submitter "<your-github-handle>" \
  --submission-id "2026-12-22_<your-handle>_<model>"

# For a two-seat Arena run:
uv run python -m ptcgbench.harbor.leaderboard_cli pack \
  --arena-run jobs/arena/my-arena-run \
  --submitter "<your-github-handle>" \
  --submission-id "2026-12-22_<your-handle>_arena"
```

### Step 3: Verify Locally & Open a Pull Request

```bash
PYTHONHASHSEED=0 uv run python -m ptcgbench.harbor.leaderboard_cli verify \
  --submission leaderboard/submissions/<submission_id>
```

Commit **only** `leaderboard/submissions/<submission_id>/` and open a PR. GitHub Actions CI will automatically:
1. Replay every `action_log.jsonl` from scratch inside `ptcg-engine` (`PYTHONHASHSEED=0`) to verify move legality, opponent determinism, prize counts, and final winner;
2. Dry-run the global Glicko-2 rebuild;
3. Upon merge to `main`, recompute and publish `leaderboard/generated/ratings.json` and `LEADERBOARD.md`.

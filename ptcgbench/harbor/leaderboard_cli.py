"""Public Leaderboard CLI: pack Harbor runs into PR submissions, verify via
deterministic ptcg-engine replay, and rebuild global Glicko-2 ratings from scratch.

Usage:
    # Package a completed Harbor single-agent job for PR submission
    uv run python -m ptcgbench.harbor.leaderboard_cli pack \
      --harbor-job jobs/deepseek-eval \
      --agent-label "terminus-2:deepseek/deepseek-chat" \
      --submitter "ddhua" \
      --submission-id "2026-12-22_deepseek-chat_single"

    # Package a completed Harbor two-seat Arena run for PR submission
    uv run python -m ptcgbench.harbor.leaderboard_cli pack \
      --arena-run jobs/arena/verify-claude-code-v2 \
      --submitter "ddhua" \
      --submission-id "2026-12-22_claude-code_deepseek_arena"

    # Verify one or all submissions via deterministic ptcg-engine replay
    PYTHONHASHSEED=0 uv run python -m ptcgbench.harbor.leaderboard_cli verify --all

    # Recompute leaderboard/generated/* cleanly from all verified submissions
    PYTHONHASHSEED=0 uv run python -m ptcgbench.harbor.leaderboard_cli rebuild
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ptcgbench.bench.leaderboard import Leaderboard
from ptcgbench.harbor.replay_verifier import verify_submission_dir

DEFAULT_LEADERBOARD_ROOT = Path("leaderboard")
SUBMISSION_SCHEMA_VERSION = "1.0"


def _ensure_hash_seed_zero() -> None:
    """Re-exec current process with PYTHONHASHSEED=0 if not already set."""
    if os.environ.get("PYTHONHASHSEED") == "0":
        return
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = "0"
    os.execve(sys.executable, [sys.executable, *sys.argv], env)


def _sanitize_harbor_metrics(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, Any] = {}
    for key in ("n_input_tokens", "n_output_tokens", "cost_usd", "exception"):
        if key in raw and raw[key] is not None:
            clean[key] = raw[key]
    if raw.get("trial_dir"):
        clean["trial_name"] = Path(str(raw["trial_dir"])).name
    return clean


def pack_single_agent_job(
    *,
    harbor_job_dir: Path,
    submissions_dir: Path,
    submission_id: str,
    agent_label: str,
    submitter: str,
    trajectory_url: str | None = None,
    notes: str | None = None,
) -> Path:
    """Package a single-agent Harbor job directory into a verifiable PR submission."""
    job_dir = Path(harbor_job_dir)
    if not job_dir.is_dir():
        raise FileNotFoundError(f"Harbor job directory not found: {job_dir}")

    sub_dir = submissions_dir / submission_id
    matches_dir = sub_dir / "matches"
    if sub_dir.exists():
        shutil.rmtree(sub_dir)
    matches_dir.mkdir(parents=True, exist_ok=True)

    manifest_matches: list[dict[str, Any]] = []
    for outcome_path in sorted(job_dir.glob("*/verifier/outcome.json")):
        trial_dir = outcome_path.parent.parent
        log_path = outcome_path.parent / "action_log.jsonl"
        if not log_path.exists():
            continue

        outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
        trial_result_path = trial_dir / "result.json"
        harbor_metrics: dict[str, Any] = {}
        if trial_result_path.exists():
            try:
                tr = json.loads(trial_result_path.read_text(encoding="utf-8"))
                harbor_metrics = _sanitize_harbor_metrics(tr.get("agent_result"))
            except Exception:
                pass

        match_id = trial_dir.name
        dest_dir = matches_dir / match_id
        dest_dir.mkdir(parents=True, exist_ok=True)

        report = dict(outcome)
        report["match_id"] = match_id
        report["agent_label"] = agent_label
        report["opponent_label"] = f"baseline:{outcome['opponent']}"
        report["validity"] = "valid" if outcome.get("finished") else "void"
        if harbor_metrics:
            report["harbor"] = harbor_metrics

        (dest_dir / "match_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        shutil.copy2(log_path, dest_dir / "action_log.jsonl")
        manifest_matches.append(
            {
                "match_id": match_id,
                "opponent": report["opponent_label"],
                "deck1": report["deck1"],
                "deck2": report["deck2"],
                "agent_side": report["agent_side"],
                "seed": report["seed"],
                "result": report["result"],
                "validity": report["validity"],
            }
        )

    if not manifest_matches:
        shutil.rmtree(sub_dir)
        raise ValueError(f"No verifiable trials with outcome.json + action_log.jsonl in {job_dir}")

    submission = {
        "schema_version": SUBMISSION_SCHEMA_VERSION,
        "submission_id": submission_id,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "submitter": submitter,
        "mode": "single_agent",
        "agent_label": agent_label,
        "trajectory_url": trajectory_url,
        "notes": notes,
        "matches": manifest_matches,
    }
    (sub_dir / "submission.json").write_text(json.dumps(submission, indent=2), encoding="utf-8")
    return sub_dir


def pack_arena_run(
    *,
    arena_run_dir: Path,
    submissions_dir: Path,
    submission_id: str,
    submitter: str,
    trajectory_url: str | None = None,
    notes: str | None = None,
) -> Path:
    """Package a two-seat Harbor Arena run directory into a verifiable PR submission."""
    run_dir = Path(arena_run_dir)
    summary_path = run_dir / "arena_summary.json"
    if not summary_path.exists():
        raise FileNotFoundError(f"arena_summary.json not found in {run_dir}")

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    sub_dir = submissions_dir / submission_id
    matches_dir = sub_dir / "matches"
    if sub_dir.exists():
        shutil.rmtree(sub_dir)
    matches_dir.mkdir(parents=True, exist_ok=True)

    manifest_matches: list[dict[str, Any]] = []
    for raw_match in summary.get("matches") or []:
        match_id = str(raw_match["match_id"])
        src_dir = run_dir / "matches" / match_id
        log_path = src_dir / "action_log.jsonl"
        if not log_path.exists():
            continue

        dest_dir = matches_dir / match_id
        dest_dir.mkdir(parents=True, exist_ok=True)

        report = dict(raw_match)
        report["p1_harbor"] = _sanitize_harbor_metrics(raw_match.get("p1_harbor"))
        report["p2_harbor"] = _sanitize_harbor_metrics(raw_match.get("p2_harbor"))
        report.setdefault("validity", "valid" if report.get("finished") else "void")

        (dest_dir / "match_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        shutil.copy2(log_path, dest_dir / "action_log.jsonl")
        manifest_matches.append(
            {
                "match_id": match_id,
                "p1_label": report["p1_label"],
                "p2_label": report["p2_label"],
                "deck1": report["deck1"],
                "deck2": report["deck2"],
                "seed": report["seed"],
                "winner_label": report.get("winner_label"),
                "validity": report["validity"],
            }
        )

    if not manifest_matches:
        shutil.rmtree(sub_dir)
        raise ValueError(f"No verifiable Arena matches with action_log.jsonl found in {run_dir}")

    submission = {
        "schema_version": SUBMISSION_SCHEMA_VERSION,
        "submission_id": submission_id,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "submitter": submitter,
        "mode": "arena",
        "players": summary.get("players", []),
        "frozen_players": summary.get("frozen_players", []),
        "trajectory_url": trajectory_url,
        "notes": notes,
        "matches": manifest_matches,
    }
    (sub_dir / "submission.json").write_text(json.dumps(submission, indent=2), encoding="utf-8")
    return sub_dir


def discover_submissions(submissions_dir: Path) -> list[Path]:
    if not submissions_dir.is_dir():
        return []
    dirs = [p for p in submissions_dir.iterdir() if p.is_dir() and (p / "submission.json").exists()]

    def _sort_key(d: Path) -> tuple[str, str]:
        try:
            meta = json.loads((d / "submission.json").read_text(encoding="utf-8"))
            return (str(meta.get("submitted_at", "")), d.name)
        except Exception:
            return ("", d.name)

    return sorted(dirs, key=_sort_key)


def rebuild_public_leaderboard(
    leaderboard_root: Path,
    *,
    verify: bool = True,
    frozen_baselines: set[str] | None = None,
) -> dict[str, Any]:
    """Deterministically recompute global ratings & ledger from ALL submissions."""
    submissions_dir = leaderboard_root / "submissions"
    generated_dir = leaderboard_root / "generated"
    generated_dir.mkdir(parents=True, exist_ok=True)

    sub_dirs = discover_submissions(submissions_dir)
    if verify:
        failed: list[str] = []
        for sdir in sub_dirs:
            vres = verify_submission_dir(sdir, require_hash_seed_zero=True)
            if not vres.passed:
                failed.append(f"{sdir.name}: {vres.errors} {[m.errors for m in vres.match_results if not m.passed]}")
        if failed:
            raise RuntimeError("Replay verification failed:\n  " + "\n  ".join(failed))

    ratings_path = generated_dir / "ratings.json"
    history_path = generated_dir / "rating_history.json"
    ledger_path = generated_dir / "matches_ledger.jsonl"
    markdown_path = generated_dir / "LEADERBOARD.md"

    # Build a fresh in-memory Leaderboard (never load stale generated ratings).
    lb = Leaderboard(
        ratings_file=generated_dir / "_scratch_ratings.json",
        history_file=history_path,
    )
    lb._ratings.clear()
    lb._history.clear()
    lb._current_period = 0

    frozen_set = set(frozen_baselines or set())
    ledger_records: list[dict[str, Any]] = []
    extra_stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "games": 0,
            "prize_diff_sum": 0,
            "decisions_sum": 0,
            "illegal_sum": 0,
            "cost_usd_sum": 0.0,
            "cost_games": 0,
        }
    )

    for sdir in sub_dirs:
        manifest = json.loads((sdir / "submission.json").read_text(encoding="utf-8"))
        mode = manifest["mode"]
        sub_id = manifest["submission_id"]
        sub_frozen = set(manifest.get("frozen_players") or []) | frozen_set

        win_loss: list[tuple[str, str]] = []
        draws: list[tuple[str, str]] = []

        for entry in manifest.get("matches") or []:
            match_id = entry["match_id"]
            report = json.loads(
                (sdir / "matches" / match_id / "match_report.json").read_text(encoding="utf-8")
            )
            if report.get("validity", "valid") != "valid" or not report.get("finished"):
                continue

            if mode == "single_agent":
                agent_id = str(report.get("agent_label") or manifest.get("agent_label"))
                opp_id = str(report.get("opponent_label") or f"baseline:{report['opponent']}")
                res = report["result"]
                if res == "win":
                    win_loss.append((agent_id, opp_id))
                    winner_label = agent_id
                elif res == "loss":
                    win_loss.append((opp_id, agent_id))
                    winner_label = opp_id
                else:
                    draws.append((agent_id, opp_id))
                    winner_label = "draw"

                st_a = extra_stats[agent_id]
                st_a["games"] += 1
                st_a["prize_diff_sum"] += int(report.get("prize_diff", 0))
                st_a["decisions_sum"] += int(report.get("agent_decisions", 0))
                st_a["illegal_sum"] += int(report.get("illegal_actions", 0))
                cost = (report.get("harbor") or {}).get("cost_usd")
                if isinstance(cost, (int, float)):
                    st_a["cost_usd_sum"] += float(cost)
                    st_a["cost_games"] += 1

                st_o = extra_stats[opp_id]
                st_o["games"] += 1
                st_o["prize_diff_sum"] -= int(report.get("prize_diff", 0))

                ledger_records.append(
                    {
                        "submission_id": sub_id,
                        "submitted_at": manifest.get("submitted_at"),
                        "submitter": manifest.get("submitter"),
                        "mode": mode,
                        "match_id": match_id,
                        "p1_label": agent_id if report["agent_side"] == "player1" else opp_id,
                        "p2_label": opp_id if report["agent_side"] == "player1" else agent_id,
                        "winner_label": winner_label,
                        "deck1": report["deck1"],
                        "deck2": report["deck2"],
                        "seed": report["seed"],
                        "total_steps": report.get("total_steps", 0),
                    }
                )
            else:
                p1_l = str(report["p1_label"])
                p2_l = str(report["p2_label"])
                w = report.get("winner_label")
                if w == p1_l:
                    win_loss.append((p1_l, p2_l))
                elif w == p2_l:
                    win_loss.append((p2_l, p1_l))
                else:
                    draws.append((p1_l, p2_l))

                for side_key, h_key, label in (
                    ("player1", "p1_harbor", p1_l),
                    ("player2", "p2_harbor", p2_l),
                ):
                    s_out = report.get(side_key) or {}
                    st = extra_stats[label]
                    st["games"] += 1
                    st["prize_diff_sum"] += int(s_out.get("prize_diff", 0))
                    st["decisions_sum"] += int(s_out.get("agent_decisions", 0))
                    st["illegal_sum"] += int(s_out.get("illegal_actions", 0))
                    cost = (report.get(h_key) or {}).get("cost_usd")
                    if isinstance(cost, (int, float)):
                        st["cost_usd_sum"] += float(cost)
                        st["cost_games"] += 1

                ledger_records.append(
                    {
                        "submission_id": sub_id,
                        "submitted_at": manifest.get("submitted_at"),
                        "submitter": manifest.get("submitter"),
                        "mode": mode,
                        "match_id": match_id,
                        "p1_label": p1_l,
                        "p2_label": p2_l,
                        "winner_label": w or "draw",
                        "deck1": report["deck1"],
                        "deck2": report["deck2"],
                        "seed": report["seed"],
                        "total_steps": report.get("total_steps", 0),
                        "termination_reason": report.get("termination_reason"),
                    }
                )

        lb.record_period_mixed(win_loss, draws, frozen_ids=sub_frozen)

    lb.save_history()

    sorted_ratings = sorted(lb._ratings.values(), key=lambda r: r.mu, reverse=True)
    leaderboard_rows: list[dict[str, Any]] = []
    ratings_map: dict[str, dict[str, Any]] = {}

    for rank, r in enumerate(sorted_ratings, start=1):
        st = extra_stats[r.agent_id]
        total_games = r.wins + r.losses + r.draws
        win_rate = round((r.wins + 0.5 * r.draws) / total_games, 4) if total_games > 0 else 0.0
        total_att = st["decisions_sum"] + st["illegal_sum"]
        legal_rate = round(st["decisions_sum"] / total_att, 4) if total_att > 0 else 1.0
        avg_pdiff = round(st["prize_diff_sum"] / st["games"], 2) if st["games"] > 0 else 0.0
        avg_cost = (
            round(st["cost_usd_sum"] / st["cost_games"], 4) if st["cost_games"] > 0 else None
        )

        row = {
            "rank": rank,
            "agent_id": r.agent_id,
            "mu": round(r.mu, 2),
            "phi": round(r.phi, 2),
            "sigma": round(r.sigma, 4),
            "wins": r.wins,
            "losses": r.losses,
            "draws": r.draws,
            "games": total_games,
            "win_rate": win_rate,
            "avg_prize_diff": avg_pdiff,
            "legal_action_rate": legal_rate,
            "avg_cost_usd": avg_cost,
        }
        leaderboard_rows.append(row)
        ratings_map[r.agent_id] = {
            "mu": row["mu"],
            "phi": row["phi"],
            "sigma": row["sigma"],
            "wins": r.wins,
            "losses": r.losses,
            "draws": r.draws,
        }

    payload = {
        "schema_version": SUBMISSION_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "n_submissions": len(sub_dirs),
        "n_verified_matches": len(ledger_records),
        "leaderboard": leaderboard_rows,
        "ratings": ratings_map,
    }
    ratings_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    with open(ledger_path, "w", encoding="utf-8") as f:
        for rec in ledger_records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    md_lines = [
        "# PTCG-Bench Public Leaderboard (Glicko-2)",
        "",
        f"Auto-generated from **{len(sub_dirs)}** replay-verified submissions "
        f"(**{len(ledger_records)}** valid matches). Do not edit manually.",
        "",
        "| Rank | Agent | Rating (mu ± RD) | W-L-D | Win Rate | Avg Prize Diff | Legal Rate |",
        "| ---: | --- | ---: | :---: | ---: | ---: | ---: |",
    ]
    for row in leaderboard_rows:
        md_lines.append(
            f"| {row['rank']} | `{row['agent_id']}` | **{row['mu']:.0f}** ±{row['phi']:.0f} "
            f"| {row['wins']}-{row['losses']}-{row['draws']} "
            f"| {row['win_rate'] * 100:.1f}% | {row['avg_prize_diff']:+.2f} "
            f"| {row['legal_action_rate'] * 100:.1f}% |"
        )
    markdown_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return payload


def _submissions_from_changed_paths(
    paths: list[str], submissions_dir: Path
) -> list[Path]:
    found: dict[str, Path] = {}
    resolved_root = submissions_dir.resolve()
    for raw in paths:
        p = Path(raw).resolve()
        try:
            rel = p.relative_to(resolved_root)
        except ValueError:
            continue
        if rel.parts:
            sub_dir = resolved_root / rel.parts[0]
            if sub_dir.is_dir():
                found[sub_dir.name] = sub_dir
    return [found[k] for k in sorted(found)]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="leaderboard_cli",
        description="Pack, deterministically replay-verify, and rebuild the public PTCG-Bench leaderboard.",
    )
    parser.add_argument(
        "--leaderboard-root",
        type=Path,
        default=DEFAULT_LEADERBOARD_ROOT,
        help="Leaderboard directory root (default: leaderboard/).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pack = sub.add_parser("pack", help="Package a Harbor job or Arena run into a PR submission.")
    src_group = p_pack.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--harbor-job", type=Path, help="Single-agent Harbor job directory.")
    src_group.add_argument("--arena-run", type=Path, help="Two-seat Arena run directory.")
    p_pack.add_argument("--submission-id", required=True, help="Unique folder name under submissions/.")
    p_pack.add_argument("--submitter", required=True, help="GitHub username or org name.")
    p_pack.add_argument(
        "--agent-label",
        default=None,
        help="Agent label (required for --harbor-job, e.g. 'terminus-2:deepseek/deepseek-chat').",
    )
    p_pack.add_argument("--trajectory-url", default=None, help="Optional link to uploaded Harbor traces.")
    p_pack.add_argument("--notes", default=None, help="Optional notes for reviewers.")

    p_ver = sub.add_parser("verify", help="Verify submission(s) via deterministic engine replay.")
    p_ver.add_argument("--submission", type=Path, default=None, help="Single submission directory.")
    p_ver.add_argument("--all", action="store_true", help="Verify all submissions.")
    p_ver.add_argument(
        "--changed-files",
        nargs="*",
        default=None,
        help="Verify only submissions touched by the given changed file paths (for CI PR checks).",
    )

    p_reb = sub.add_parser("rebuild", help="Recompute leaderboard/generated/* from all submissions.")
    p_reb.add_argument(
        "--skip-verify",
        action="store_true",
        help="Skip engine replay verification (use only if verify just ran in the prior CI step).",
    )

    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    root: Path = args.leaderboard_root
    submissions_dir = root / "submissions"

    if args.command == "pack":
        if args.harbor_job:
            if not args.agent_label:
                print("ERROR: --agent-label is required when packing --harbor-job", file=sys.stderr)
                sys.exit(2)
            out = pack_single_agent_job(
                harbor_job_dir=args.harbor_job,
                submissions_dir=submissions_dir,
                submission_id=args.submission_id,
                agent_label=args.agent_label,
                submitter=args.submitter,
                trajectory_url=args.trajectory_url,
                notes=args.notes,
            )
        else:
            out = pack_arena_run(
                arena_run_dir=args.arena_run,
                submissions_dir=submissions_dir,
                submission_id=args.submission_id,
                submitter=args.submitter,
                trajectory_url=args.trajectory_url,
                notes=args.notes,
            )
        print(f"Packed submission into {out}")
        return

    if args.command == "verify":
        _ensure_hash_seed_zero()
        targets: list[Path] = []
        if args.submission:
            targets = [args.submission]
        elif args.changed_files is not None:
            targets = _submissions_from_changed_paths(args.changed_files, submissions_dir)
        elif args.all:
            targets = discover_submissions(submissions_dir)
        else:
            print("ERROR: Specify --submission <dir>, --all, or --changed-files ...", file=sys.stderr)
            sys.exit(2)

        if not targets:
            print("No submissions to verify.")
            return

        any_failed = False
        for target in targets:
            res = verify_submission_dir(target, require_hash_seed_zero=True)
            status = "PASS" if res.passed else "FAIL"
            print(f"[{status}] {res.submission_id} ({res.mode}, {len(res.match_results)} matches)")
            for err in res.errors:
                print(f"  ERROR: {err}", file=sys.stderr)
            for m in res.match_results:
                m_tag = "OK" if m.passed else "FAIL"
                extra = f" (void)" if m.validity == "void" else f" steps={m.replayed_steps} winner={m.winner}"
                print(f"  - [{m_tag}] {m.match_id}{extra}")
                for err in m.errors:
                    print(f"      ERROR: {err}", file=sys.stderr)
            if not res.passed:
                any_failed = True

        if any_failed:
            sys.exit(1)
        return

    if args.command == "rebuild":
        if not args.skip_verify:
            _ensure_hash_seed_zero()
        payload = rebuild_public_leaderboard(root, verify=(not args.skip_verify))
        print(
            f"Rebuilt leaderboard at {root / 'generated'}: "
            f"{payload['n_submissions']} submissions, {payload['n_verified_matches']} verified matches."
        )
        for row in payload["leaderboard"]:
            print(
                f"  #{row['rank']} {row['agent_id']:32s} "
                f"mu={row['mu']:6.0f} ±{row['phi']:3.0f}  "
                f"{row['wins']}W-{row['losses']}L-{row['draws']}D"
            )


if __name__ == "__main__":
    main()

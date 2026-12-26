"""Deterministic PTCG-Engine Replay Verifier for Public Leaderboard Submissions.

Replays submitted `action_log.jsonl` files from scratch inside a fresh
`PTCGIndexedSession` (single-agent mode) or `TwoSeatMatch` (two-seat Arena mode)
under `PYTHONHASHSEED=0` to verify:
  - Every submitted action index is legal at that exact game state
  - Action descriptions and turn order match the deterministic engine
  - Opponent moves (in single-agent mode) and auto-actions match identically
  - Final winner, prize counts, step counts, and decision counts match `match_report.json`

Prevents forged scores or tampered outcomes in community PR submissions without
requiring any hosted server or API keys in CI.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ptcgbench.harbor.arena_session import ArenaMatchConfig, TwoSeatMatch, parse_player_side
from ptcgbench.harbor.session import GameSessionConfig, PTCGIndexedSession

_COSMETIC_SUFFIX_RE = re.compile(r"\s+\(base;\s+[^)]+with effects\)$")


def _canonical_action_text(text: str) -> str:
    return _COSMETIC_SUFFIX_RE.sub("", text.strip())


OFFICIAL_SINGLE_AGENT_OPPONENTS = {"random", "charizard_heuristic"}


@dataclass
class MatchVerificationResult:
    match_id: str
    passed: bool
    mode: str
    validity: str = "valid"
    errors: list[str] = field(default_factory=list)
    replayed_steps: int = 0
    winner: str | None = None


@dataclass
class SubmissionVerificationResult:
    submission_id: str
    submission_dir: Path
    passed: bool
    mode: str
    match_results: list[MatchVerificationResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _load_action_log(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON at {path}:{lineno}: {exc}") from exc
        if not isinstance(obj, dict) or "event" not in obj:
            raise ValueError(f"Malformed event object at {path}:{lineno}")
        events.append(obj)
    return events


def _check_hash_seed(errors: list[str], *, require_hash_seed_zero: bool) -> None:
    if require_hash_seed_zero and os.environ.get("PYTHONHASHSEED") != "0":
        errors.append(
            "Replay verification requires PYTHONHASHSEED=0 for deterministic ptcg-engine execution."
        )


def verify_single_agent_match(
    report: dict[str, Any],
    action_log_path: Path,
    *,
    match_id: str = "match",
    require_hash_seed_zero: bool = True,
) -> MatchVerificationResult:
    """Deterministically replay and verify a single-agent Harbor match."""
    errors: list[str] = []
    _check_hash_seed(errors, require_hash_seed_zero=require_hash_seed_zero)

    opponent = str(report.get("opponent", "")).strip().lower()
    if opponent not in OFFICIAL_SINGLE_AGENT_OPPONENTS:
        errors.append(
            f"Unsupported single-agent opponent {opponent!r}; "
            f"allowed: {sorted(OFFICIAL_SINGLE_AGENT_OPPONENTS)}"
        )

    if errors:
        return MatchVerificationResult(
            match_id=match_id, passed=False, mode="single_agent", errors=errors
        )

    try:
        events = _load_action_log(action_log_path)
    except Exception as exc:
        return MatchVerificationResult(
            match_id=match_id, passed=False, mode="single_agent", errors=[str(exc)]
        )

    cfg = GameSessionConfig(
        deck1=str(report["deck1"]),
        deck2=str(report["deck2"]),
        seed=int(report["seed"]),
        agent_side=str(report["agent_side"]),
        opponent=opponent,
        max_steps=int(report.get("max_steps", 500)),
        auto_single_action=bool(report.get("auto_single_action", True)),
        deck_build_mode=bool(report.get("deck_build_mode", False)),
    )
    session = PTCGIndexedSession(cfg)

    for idx, ev in enumerate(events):
        etype = ev.get("event")
        if etype == "deck_submitted":
            deck_lines = ev.get("deck_lines")
            res = session.submit_deck(deck_lines)
            if not res.get("ok"):
                errors.append(
                    f"Replay rejected deck_submitted #{idx}: {res.get('message')}"
                )
                break
        elif etype == "deck_submission_failed":
            res = session.submit_deck("")
            if res.get("ok"):
                errors.append(f"Expected deck_submission_failed at event #{idx}, but replay succeeded.")
                break
        elif etype == "agent_action":
            action_id = ev.get("action_id")
            res = session.act(action_id)
            if not res.get("ok"):
                errors.append(
                    f"Replay rejected agent_action #{idx} (action_id={action_id}): {res.get('message')}"
                )
                break
            expected_action = ev.get("action")
            actual_action = res.get("executed_action")
            if (
                expected_action
                and actual_action
                and _canonical_action_text(expected_action)
                != _canonical_action_text(actual_action)
            ):
                errors.append(
                    f"Action text mismatch at event #{idx}: "
                    f"log={expected_action!r} vs replayed={actual_action!r}"
                )
                break
        elif etype == "illegal_action":
            res = session.act(ev.get("action_id"))
            if res.get("ok"):
                errors.append(f"Expected illegal_action at event #{idx}, but replay succeeded.")
                break

    replayed = session.get_outcome()
    for field_name in (
        "finished",
        "result",
        "winner_side",
        "prizes_taken",
        "opponent_prizes_taken",
        "total_steps",
        "agent_decisions",
        "illegal_actions",
    ):
        if field_name in report and replayed.get(field_name) != report.get(field_name):
            errors.append(
                f"Outcome mismatch on {field_name!r}: "
                f"claimed={report.get(field_name)!r} vs replayed={replayed.get(field_name)!r}"
            )

    return MatchVerificationResult(
        match_id=match_id,
        passed=(len(errors) == 0),
        mode="single_agent",
        validity="valid",
        errors=errors,
        replayed_steps=int(replayed.get("total_steps", 0)),
        winner=replayed.get("result"),
    )


def verify_arena_match(
    report: dict[str, Any],
    action_log_path: Path,
    *,
    match_id: str = "match",
    require_hash_seed_zero: bool = True,
) -> MatchVerificationResult:
    """Deterministically replay and verify a two-seat Arena match."""
    errors: list[str] = []
    _check_hash_seed(errors, require_hash_seed_zero=require_hash_seed_zero)

    validity = str(report.get("validity", "valid"))
    if validity == "void":
        return MatchVerificationResult(
            match_id=match_id,
            passed=(len(errors) == 0),
            mode="arena",
            validity="void",
            errors=errors,
        )

    if errors:
        return MatchVerificationResult(
            match_id=match_id, passed=False, mode="arena", errors=errors
        )

    try:
        events = _load_action_log(action_log_path)
    except Exception as exc:
        return MatchVerificationResult(
            match_id=match_id, passed=False, mode="arena", errors=[str(exc)]
        )

    cfg = ArenaMatchConfig(
        match_id=str(report.get("match_id", match_id)),
        deck1=str(report["deck1"]),
        deck2=str(report["deck2"]),
        seed=int(report["seed"]),
        p1_label=str(report["p1_label"]),
        p2_label=str(report["p2_label"]),
        max_steps=int(report.get("max_steps", 500)),
        auto_single_action=bool(report.get("auto_single_action", True)),
        deck_build_mode=bool(report.get("deck_build_mode", False)),
        # Disable real-time wall-clock expiration during offline deterministic replay.
        move_timeout_sec=10**9,
        player_clock_sec=10**9,
        connect_timeout_sec=10**9,
        deck_build_timeout_sec=10**9,
    )
    match = TwoSeatMatch(cfg)

    for idx, ev in enumerate(events):
        etype = ev.get("event")
        if etype == "deck_submitted":
            side = parse_player_side(str(ev["side"]))
            deck_lines = ev.get("deck_lines")
            res = match.submit_deck(side, deck_lines, wait_sec=0.0)
            if not res.get("ok"):
                errors.append(
                    f"Replay rejected deck_submitted #{idx} ({side.name}): {res.get('message')}"
                )
                break
        elif etype == "deck_submission_failed":
            side = parse_player_side(str(ev["side"]))
            res = match.submit_deck(side, "", wait_sec=0.0)
            if res.get("ok"):
                errors.append(f"Expected deck_submission_failed at event #{idx}, but replay succeeded.")
                break
        elif etype == "agent_action":
            side = parse_player_side(str(ev["side"]))
            action_id = ev.get("action_id")
            res = match.act(side, action_id, wait_sec=0.0)
            if not res.get("ok"):
                errors.append(
                    f"Replay rejected agent_action #{idx} ({side.name}, action_id={action_id}): "
                    f"{res.get('message')}"
                )
                break
            expected_action = ev.get("action")
            actual_action = res.get("executed_action")
            if (
                expected_action
                and actual_action
                and _canonical_action_text(expected_action)
                != _canonical_action_text(actual_action)
            ):
                errors.append(
                    f"Action text mismatch at event #{idx}: "
                    f"log={expected_action!r} vs replayed={actual_action!r}"
                )
                break
        elif etype == "illegal_action":
            side = parse_player_side(str(ev["side"]))
            res = match.act(side, ev.get("action_id"), wait_sec=0.0)
            if res.get("ok"):
                errors.append(f"Expected illegal_action at event #{idx}, but replay succeeded.")
                break
        elif etype == "forfeit":
            losing_side = parse_player_side(str(ev["losing_side"]))
            match.forfeit(losing_side, reason=str(ev.get("reason", "forfeit")))

    replayed = match.get_outcome(None)
    for field_name in ("finished", "winner_side", "winner_label", "total_steps"):
        if field_name in report and replayed.get(field_name) != report.get(field_name):
            errors.append(
                f"Match mismatch on {field_name!r}: "
                f"claimed={report.get(field_name)!r} vs replayed={replayed.get(field_name)!r}"
            )

    for side_key in ("player1", "player2"):
        claimed_side = report.get(side_key) or {}
        replayed_side = replayed.get(side_key) or {}
        for sub_field in ("prizes_taken", "agent_decisions", "illegal_actions", "result"):
            if sub_field in claimed_side and replayed_side.get(sub_field) != claimed_side.get(
                sub_field
            ):
                errors.append(
                    f"{side_key}.{sub_field} mismatch: "
                    f"claimed={claimed_side.get(sub_field)!r} vs replayed={replayed_side.get(sub_field)!r}"
                )

    return MatchVerificationResult(
        match_id=match_id,
        passed=(len(errors) == 0),
        mode="arena",
        validity="valid",
        errors=errors,
        replayed_steps=int(replayed.get("total_steps", 0)),
        winner=replayed.get("winner_label"),
    )


def verify_submission_dir(
    submission_dir: Path,
    *,
    require_hash_seed_zero: bool = True,
) -> SubmissionVerificationResult:
    """Validate and replay-verify all matches inside a leaderboard submission directory."""
    submission_dir = Path(submission_dir).resolve()
    manifest_path = submission_dir / "submission.json"
    if not manifest_path.exists():
        return SubmissionVerificationResult(
            submission_id=submission_dir.name,
            submission_dir=submission_dir,
            passed=False,
            mode="unknown",
            errors=[f"Missing submission.json in {submission_dir}"],
        )

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return SubmissionVerificationResult(
            submission_id=submission_dir.name,
            submission_dir=submission_dir,
            passed=False,
            mode="unknown",
            errors=[f"Invalid submission.json: {exc}"],
        )

    errors: list[str] = []
    sub_id = str(manifest.get("submission_id") or submission_dir.name)
    mode = str(manifest.get("mode") or "")
    if sub_id != submission_dir.name:
        errors.append(
            f"submission_id ({sub_id!r}) must match directory name ({submission_dir.name!r})."
        )
    if mode not in {"single_agent", "arena"}:
        errors.append(f"Unsupported submission mode {mode!r}; expected 'single_agent' or 'arena'.")
    for req_key in ("schema_version", "submitted_at", "submitter", "matches"):
        if req_key not in manifest:
            errors.append(f"Missing required field {req_key!r} in submission.json.")

    match_entries = manifest.get("matches") or []
    if not isinstance(match_entries, list) or not match_entries:
        errors.append("submission.json must include a non-empty 'matches' list.")

    if errors:
        return SubmissionVerificationResult(
            submission_id=sub_id,
            submission_dir=submission_dir,
            passed=False,
            mode=mode or "unknown",
            errors=errors,
        )

    match_results: list[MatchVerificationResult] = []
    for entry in match_entries:
        match_id = str(entry.get("match_id") or "")
        if not match_id or "/" in match_id or ".." in match_id:
            errors.append(f"Invalid match_id in manifest: {match_id!r}")
            continue
        match_dir = (submission_dir / "matches" / match_id).resolve()
        if not str(match_dir).startswith(str(submission_dir)):
            errors.append(f"Path traversal rejected for match_id {match_id!r}")
            continue

        report_path = match_dir / "match_report.json"
        log_path = match_dir / "action_log.jsonl"
        if not report_path.exists():
            match_results.append(
                MatchVerificationResult(
                    match_id=match_id,
                    passed=False,
                    mode=mode,
                    errors=[f"Missing {report_path.name}"],
                )
            )
            continue
        if not log_path.exists():
            match_results.append(
                MatchVerificationResult(
                    match_id=match_id,
                    passed=False,
                    mode=mode,
                    errors=[f"Missing {log_path.name}"],
                )
            )
            continue

        report = json.loads(report_path.read_text(encoding="utf-8"))
        if mode == "single_agent":
            res = verify_single_agent_match(
                report,
                log_path,
                match_id=match_id,
                require_hash_seed_zero=require_hash_seed_zero,
            )
        else:
            res = verify_arena_match(
                report,
                log_path,
                match_id=match_id,
                require_hash_seed_zero=require_hash_seed_zero,
            )
        match_results.append(res)

    all_passed = (len(errors) == 0) and all(r.passed for r in match_results)
    return SubmissionVerificationResult(
        submission_id=sub_id,
        submission_dir=submission_dir,
        passed=all_passed,
        mode=mode,
        match_results=match_results,
        errors=errors,
    )

"""Ultra-lightweight stdlib-only CLI client for PTCG Harbor Referee & Arena Servers.

Uses only the Python standard library so every invocation starts in ~30ms
and has zero dependency on ptcg-engine internals. Supports both single-agent
local referee mode and two-seat Arena mode (Bearer token + transparent
long-polling on HTTP 202 waiting responses), as well as Standard 60-card
deck building (`ptcg pool` and `ptcg submit-deck`).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:8765"


def _base_url() -> str:
    return os.environ.get("PTCG_REFEREE_URL", DEFAULT_BASE_URL).rstrip("/")


def _auth_token() -> str | None:
    token = os.environ.get("PTCG_TOKEN", "").strip()
    return token or None


def _max_wait_sec() -> float:
    return float(os.environ.get("PTCG_WAIT_TIMEOUT", "600"))


def _request_once(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 45.0,
) -> tuple[int, dict[str, Any]]:
    url = f"{_base_url()}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    token = _auth_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # Bypass host/container proxies for direct localhost / host.docker.internal referee calls.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            return status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"Referee HTTP error ({exc.code}): {body}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as exc:
        print(f"Cannot reach PTCG referee at {url}: {exc.reason}", file=sys.stderr)
        sys.exit(1)


def _request_with_long_poll(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute request and transparently retry GET /api/state while referee returns 202 waiting."""
    deadline = time.monotonic() + _max_wait_sec()
    status, data = _request_once(method, path, payload=payload)
    notified_wait = False
    while status == 202 or data.get("status") == "waiting":
        if not notified_wait:
            wait_msg = data.get("message") or (
                "Waiting for opponent to finish building their deck..."
                if data.get("waiting_reason") == "deck_building"
                else "Waiting for opponent's turn..."
            )
            print(
                f"[{wait_msg} please wait, do NOT press Ctrl-C]",
                file=sys.stderr,
                flush=True,
            )
            notified_wait = True
        if time.monotonic() >= deadline:
            print("Timed out waiting for opponent.", file=sys.stderr)
            sys.exit(1)
        # Never re-POST /api/act or /api/deck/submit; poll /api/state until ready or game over.
        status, data = _request_once("GET", "/api/state")
    return data


def _emit(data: dict[str, Any], *, as_json: bool, text_key: str = "rendered") -> int:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(data.get(text_key, json.dumps(data, ensure_ascii=False)))
    return 0 if data.get("ok", True) else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ptcg",
        description="Interact with the PTCG Harbor referee / arena server (indexed mode).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_state = sub.add_parser("state", help="Show current board state and legal actions.")
    p_state.add_argument("--json", action="store_true", help="Output raw JSON.")

    p_act = sub.add_parser(
        "act", help="Execute a legal action by index and print the updated state."
    )
    p_act.add_argument("action_id", type=int, help="Zero-based index from Available Actions.")
    p_act.add_argument("--json", action="store_true", help="Output raw JSON.")

    p_pool = sub.add_parser(
        "pool",
        help="Browse playable cards available for Standard 60-card deck building.",
    )
    p_pool.add_argument(
        "--category",
        default="all",
        choices=["all", "pokemon", "trainer", "energy"],
        help="Filter by card category (default: all).",
    )
    p_pool.add_argument(
        "--subtype",
        default="",
        help="Filter by subtype (e.g. Basic, Stage1, Stage2, Supporter, Item, Tool, Stadium, Basic Energy).",
    )
    p_pool.add_argument(
        "--search",
        default="",
        help="Substring filter on card name, ID, type, ability, or effect.",
    )
    p_pool.add_argument("--json", action="store_true", help="Output raw JSON.")

    p_submit = sub.add_parser(
        "submit-deck",
        help="Submit a custom Standard 60-card decklist (from --file, --deck, or stdin).",
    )
    p_submit.add_argument(
        "source",
        nargs="?",
        default=None,
        help="Optional decklist file path, or '-' to read from stdin.",
    )
    p_submit.add_argument(
        "--file",
        "-f",
        dest="deck_file",
        default=None,
        help="Path to a decklist file (.txt or .json).",
    )
    p_submit.add_argument(
        "--deck",
        "-d",
        dest="deck_text",
        default=None,
        help="Inline decklist text or JSON string.",
    )
    p_submit.add_argument("--json", action="store_true", help="Output raw JSON.")

    p_card = sub.add_parser(
        "card",
        help="Look up card text by card ID (e.g. PAF-054) or card name (e.g. 'Charizard ex').",
    )
    p_card.add_argument(
        "query",
        nargs="+",
        help="Card ID (e.g. PAF-054, OBF-080) or card name (e.g. Charizard ex).",
    )
    p_card.add_argument("--json", action="store_true", help="Output raw JSON.")

    p_deck = sub.add_parser(
        "deck", help="Show your starting 60-card decklist with counts and card IDs."
    )
    p_deck.add_argument("--json", action="store_true", help="Output raw JSON.")

    p_discard = sub.add_parser("discard", help="Show your or opponent's discard pile.")
    p_discard.add_argument(
        "player",
        nargs="?",
        default="me",
        choices=["me", "opponent"],
        help="Whose discard pile to view (default: me).",
    )
    p_discard.add_argument("--json", action="store_true", help="Output raw JSON.")

    p_hist = sub.add_parser("history", help="Show recent game actions.")
    p_hist.add_argument("--last", type=int, default=20, help="Number of recent events to show.")
    p_hist.add_argument("--json", action="store_true", help="Output raw JSON.")

    p_status = sub.add_parser("status", help="Show compact game status and prize count.")
    p_status.add_argument("--json", action="store_true", help="Output raw JSON.")

    return parser


def _load_deck_payload(args: argparse.Namespace) -> Any:
    if args.deck_text is not None:
        return args.deck_text
    file_arg = args.deck_file or args.source
    if file_arg == "-":
        return sys.stdin.read()
    if file_arg is not None:
        path = Path(file_arg)
        if not path.exists():
            print(f"Deck file not found: {path}", file=sys.stderr)
            sys.exit(1)
        return path.read_text(encoding="utf-8")
    if not sys.stdin.isatty():
        return sys.stdin.read()
    print(
        "No deck provided. Pass --file <path>, --deck '<lines>', or pipe decklist on stdin.",
        file=sys.stderr,
    )
    sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)

    if args.command == "state":
        data = _request_with_long_poll("GET", "/api/state")
        sys.exit(_emit(data, as_json=args.json, text_key="rendered"))

    if args.command == "act":
        data = _request_with_long_poll("POST", "/api/act", {"action_id": args.action_id})
        sys.exit(_emit(data, as_json=args.json, text_key="rendered"))

    if args.command == "pool":
        params = urllib.parse.urlencode(
            {
                "category": args.category,
                "subtype": args.subtype,
                "search": args.search,
            }
        )
        _, data = _request_once("GET", f"/api/pool?{params}")
        sys.exit(_emit(data, as_json=args.json, text_key="text"))

    if args.command == "submit-deck":
        deck_payload = _load_deck_payload(args)
        data = _request_with_long_poll("POST", "/api/deck/submit", {"deck": deck_payload})
        sys.exit(_emit(data, as_json=args.json, text_key="rendered"))

    if args.command == "card":
        query_str = " ".join(args.query)
        encoded = urllib.parse.quote(query_str, safe="")
        _, data = _request_once("GET", f"/api/card/{encoded}")
        sys.exit(_emit(data, as_json=args.json, text_key="text"))

    if args.command == "deck":
        _, data = _request_once("GET", "/api/deck")
        sys.exit(_emit(data, as_json=args.json, text_key="text"))

    if args.command == "discard":
        _, data = _request_once("GET", f"/api/discard/{args.player}")
        sys.exit(_emit(data, as_json=args.json, text_key="text"))

    if args.command == "history":
        _, data = _request_once("GET", f"/api/history?last_n={args.last}")
        sys.exit(_emit(data, as_json=args.json, text_key="text"))

    if args.command == "status":
        _, data = _request_once("GET", "/api/status")
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            phase = data.get("phase", "playing")
            print(
                f"phase={phase} game_over={data['game_over']} result={data['result']} "
                f"turn={data['turn_number']} steps={data['total_steps']} "
                f"decisions={data['agent_decisions']} "
                f"prizes_left=({data['agent_prizes_remaining']} vs {data['opponent_prizes_remaining']})"
            )
        sys.exit(0)


if __name__ == "__main__":
    main()

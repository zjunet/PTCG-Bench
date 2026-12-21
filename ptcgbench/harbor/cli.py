"""Ultra-lightweight stdlib-only CLI client for the PTCG Harbor Referee Server.

Uses only the Python standard library so every invocation starts in ~30ms
and has zero dependency on ptcg-engine internals.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:8765"


def _base_url() -> str:
    return os.environ.get("PTCG_REFEREE_URL", DEFAULT_BASE_URL).rstrip("/")


def _request(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    url = f"{_base_url()}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # Bypass host/container proxies for localhost referee calls.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"Referee HTTP error ({exc.code}): {body}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as exc:
        print(f"Cannot reach PTCG referee at {url}: {exc.reason}", file=sys.stderr)
        sys.exit(1)


def _emit(data: dict[str, Any], *, as_json: bool, text_key: str = "rendered") -> int:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(data.get(text_key, json.dumps(data, ensure_ascii=False)))
    return 0 if data.get("ok", True) else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ptcg",
        description="Interact with the local PTCG Harbor referee (indexed mode).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_state = sub.add_parser("state", help="Show current board state and legal actions.")
    p_state.add_argument("--json", action="store_true", help="Output raw JSON.")

    p_act = sub.add_parser(
        "act", help="Execute a legal action by index and print the updated state."
    )
    p_act.add_argument("action_id", type=int, help="Zero-based index from Available Actions.")
    p_act.add_argument("--json", action="store_true", help="Output raw JSON.")

    p_card = sub.add_parser("card", help="Look up detailed card text by card ID (e.g. OBF-125).")
    p_card.add_argument("card_id", type=str, help="Card ID shown in parentheses.")
    p_card.add_argument("--json", action="store_true", help="Output raw JSON.")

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


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)

    if args.command == "state":
        data = _request("GET", "/api/state")
        sys.exit(_emit(data, as_json=args.json, text_key="rendered"))

    if args.command == "act":
        data = _request("POST", "/api/act", {"action_id": args.action_id})
        sys.exit(_emit(data, as_json=args.json, text_key="rendered"))

    if args.command == "card":
        encoded = urllib.parse.quote(args.card_id, safe="")
        data = _request("GET", f"/api/card/{encoded}")
        sys.exit(_emit(data, as_json=args.json, text_key="text"))

    if args.command == "discard":
        data = _request("GET", f"/api/discard/{args.player}")
        sys.exit(_emit(data, as_json=args.json, text_key="text"))

    if args.command == "history":
        data = _request("GET", f"/api/history?last_n={args.last}")
        sys.exit(_emit(data, as_json=args.json, text_key="text"))

    if args.command == "status":
        data = _request("GET", "/api/status")
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(
                f"game_over={data['game_over']} result={data['result']} "
                f"turn={data['turn_number']} steps={data['total_steps']} "
                f"decisions={data['agent_decisions']} "
                f"prizes_left=({data['agent_prizes_remaining']} vs {data['opponent_prizes_remaining']})"
            )
        sys.exit(0)


if __name__ == "__main__":
    main()

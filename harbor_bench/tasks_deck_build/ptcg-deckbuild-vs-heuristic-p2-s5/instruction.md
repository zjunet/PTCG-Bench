# Pokemon TCG Deck-Building & Battle — Standard 60-Card Mode

First **build and submit your own Standard 60-card Pokemon TCG deck**, then play and win a full game as **PLAYER2** against opponent `charizard_heuristic`.

## Phase 1: Standard 60-Card Deck Building

The referee starts in **`deck_building`** phase. You must submit a valid 60-card deck before gameplay begins.

### Standard 60-Card Construction Rules
- **Exact 60 cards** total, using only card IDs from the playable engine card pool.
- **At least 1 Basic Pokémon** (required to start the game).
- **At most 4 copies per card name** combined across prints (Basic Energy cards `SVE-002`/`SVE-004`/`SVE-005`/`SVE-007`/`SVE-008` have no copy limit).
- **At most 1 Radiant Pokémon** total across your entire deck.
- **At most 1 ACE SPEC card** total across your entire deck.

### Deck-Building Commands (CLI & MCP)
- `ptcg pool [--category all|pokemon|trainer|energy] [--subtype ...] [--search <kw>]` / `ptcg_list_card_pool(...)` — Browse all playable cards with IDs, HP/Stage/Types, abilities, and rule tags (`[ACE SPEC]`, `[Radiant]`, `[Unlimited]`).
- `ptcg card <id_or_name>` / `ptcg_query_card(card_id)` — Inspect full card text, attacks, abilities, weakness, and retreat cost.
- `ptcg submit-deck --file deck.txt` (or `--deck "4 PAF-007\n..."`) / `ptcg_submit_deck(deck)` — Validate and lock in your 60-card deck. Accepts standard decklist lines (`4 Charmander PAF 007` or `4 PAF-007`) or JSON (`[{"card_id": "PAF-007", "count": 4}]` or `{"PAF-007": 4}`). If validation fails, fix the reported errors and resubmit. Once accepted, the match begins immediately and returns your opening board state.

## Phase 2: Battle (Indexed Mode)

### CLI Commands (available in bash)
- `ptcg state` — Inspect the current board (`[Active]` / `[Bench #N]`, `HP=current/max`, `[no-evolve]` = cannot evolve this turn, `Retreat`, `Weak`, `2-Prize`), your hand, recent opponent actions, and numbered `Available Actions`.
- `ptcg act <action_id>` — Execute action `<action_id>` (zero-based integer from `Available Actions`). The referee automatically resolves opponent turns and forced/hidden prompts, then prints the next board state and new `Available Actions`.
- `ptcg deck` — View your locked 60-card decklist with card counts and exact card IDs.
- `ptcg card <id_or_name>` — Look up full card text, attacks, abilities, weakness, and retreat cost.
- `ptcg discard [me|opponent]` — Inspect your or your opponent's discard pile.
- `ptcg history --last 20` — Review recent game actions.
- `ptcg status` — Check compact game progress, phase, and prize counts.

### MCP Tools (equivalent to CLI)
- `ptcg_list_card_pool(...)`, `ptcg_submit_deck(deck)`, `ptcg_get_state()`, `ptcg_act(action_id)`, `ptcg_get_deck()`, `ptcg_query_card(card_id)`, `ptcg_query_discard(player)`, `ptcg_get_history(last_n)`.

## Core Pokemon TCG Rules
1. **Win Conditions**:
   - Take all 6 Prize cards by Knocking Out opponent Pokemon (ex/V Pokemon give 2 Prizes).
   - Knock Out all of your opponent's Pokemon in play (no Bench left).
   - Your opponent cannot draw a card at the start of their turn.
2. **Per-Turn Limits & Turn 0**:
   - Attach at most 1 Energy from hand per turn (abilities/trainers may attach extra).
   - Play at most 1 Supporter and 1 Stadium per turn, and Retreat at most once per turn.
   - Basic Pokemon marked `[no-evolve]` were put into play this turn and cannot evolve yet (they can still attack if they have the required Energy).
   - The player who goes first (randomly chosen; can be PLAYER1 or PLAYER2) cannot attack or play a Supporter on Turn 0 (the opening turn of the game).

## Task Rules & Completion Condition
- **Build the deck and play the game yourself step-by-step.** Do NOT write automated scripts/bots to play the game on your behalf.
- Always choose valid integer indices from the latest `Available Actions` list.
- Keep playing until the output explicitly prints **`=== GAME OVER ===`**. Do not stop early.

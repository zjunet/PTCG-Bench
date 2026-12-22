# Pokemon TCG Battle — Indexed Mode

Win a full game of Pokemon Trading Card Game (PTCG) playing as **PLAYER2** (`charizard_ex` vs opponent `charizard_ex`).

## How to Interact with the Game

A local PTCG referee service is already running inside the container. You may interact with it using either the **`ptcg` CLI** or the **`ptcg` MCP server** (if connected to your agent harness).

### CLI Commands (available in bash)
- `ptcg state` — Inspect the current board (`[Active]` / `[Bench #N]`, `HP=current/max`, `[no-evolve]` = cannot evolve this turn, `Retreat`, `Weak`, `2-Prize`), your hand, recent opponent actions, and numbered `Available Actions`.
- `ptcg act <action_id>` — Execute action `<action_id>` (zero-based integer from `Available Actions`). The referee automatically resolves opponent turns and forced/hidden prompts, then prints the next board state and new `Available Actions`.
- `ptcg deck` — View your starting 60-card decklist with card counts and exact card IDs.
- `ptcg card <id_or_name>` — Look up full card text, attacks, abilities, weakness, and retreat cost by card ID (e.g., `ptcg card PAF-054`) or card name (e.g., `ptcg card "Charizard ex"` or `ptcg card Cleffa`).
- `ptcg discard [me|opponent]` — Inspect your or your opponent's discard pile.
- `ptcg history --last 20` — Review recent game actions.
- `ptcg status` — Check compact game progress and prize counts.

### MCP Tools (equivalent to CLI)
- `ptcg_get_state()`, `ptcg_act(action_id)`, `ptcg_get_deck()`, `ptcg_query_card(card_id)`, `ptcg_query_discard(player)`, `ptcg_get_history(last_n)`.

## Core Pokemon TCG Rules & Strategy Tips
1. **Win Conditions**:
   - Take all 6 Prize cards by Knocking Out opponent Pokemon (ex/V Pokemon give 2 Prizes).
   - Knock Out all of your opponent's Pokemon in play (no Bench left).
   - Your opponent cannot draw a card at the start of their turn.
2. **Per-Turn Limits & Turn 0**:
   - Attach at most 1 Energy from hand per turn (abilities/trainers may attach extra).
   - Play at most 1 Supporter and 1 Stadium per turn, and Retreat at most once per turn.
   - Basic Pokemon marked `[no-evolve]` were put into play this turn and cannot evolve yet (they can still attack if they have the required Energy).
   - The player who goes first (randomly chosen; can be PLAYER1 or PLAYER2) cannot attack or play a Supporter on Turn 0 (the opening turn of the game).
   - Attack action descriptions show base damage; dynamic card effects (such as `Burning Darkness` +30 per prize opponent has taken), Tools (`Defiance Band`), and Weakness apply automatically at resolution.
3. **Key `charizard_ex` Deck Lines**:
   - Set up `Charmander` and `Pidgey` early using `Buddy-Buddy Poffin`, `Arven`, and `Ultra Ball`.
   - Use `Rare Candy` to evolve `Charmander` directly into `Charizard ex` (`PAF-054`; its `Infernal Reign` ability accelerates up to 3 Basic Fire Energy from deck!) and `Pidgey` into `Pidgeot ex` (`OBF-164`; `Quick Search` finds any 1 card per turn).
   - Avoid calling `Pass turn` while you still have productive setup, evolution, energy attachment, or attack actions available.

## Task Rules & Completion Condition
- **Play the game yourself step-by-step.** Do NOT write automated scripts/bots to play the game on your behalf.
- Always choose valid integer indices from the latest `Available Actions` list.
- Keep playing until the output explicitly prints **`=== GAME OVER ===`**. Do not stop early.

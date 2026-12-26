"""Blocking Terminus-2 Harbor agent for zero-polling PTCG Arena battles.

Standard Harbor Terminus2 executes tmux commands with `block=False`, waking the
LLM every few seconds while `ptcg state` / `ptcg act` waits for an opponent's
turn. This lightweight subclass overrides `_execute_commands` to use TmuxSession's
native `block=True` for `ptcg state` and `ptcg act` commands, eliminating empty
wait steps completely.

Usage with Harbor:
    PYTHONPATH=. harbor run -p <task> -a harbor_bench.agents.blocking_terminus:BlockingTerminus2 -m deepseek/deepseek-chat
"""

from __future__ import annotations

import os
import re

from harbor.agents.terminus_2.terminus_2 import Command, Terminus2
from harbor.agents.terminus_2.tmux_session import TmuxSession

_BLOCKING_PTCG_CMD = re.compile(r"\bptcg\s+(?:state|act|submit-deck)\b")


class BlockingTerminus2(Terminus2):
    """Terminus2 variant that blocks until `ptcg state`/`ptcg act` exits."""

    def __init__(self, *args, ptcg_block_timeout_sec: float | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._ptcg_block_timeout_sec = float(
            ptcg_block_timeout_sec
            if ptcg_block_timeout_sec is not None
            else os.environ.get("PTCG_BLOCK_TIMEOUT_SEC", "300")
        )

    async def _execute_commands(
        self,
        commands: list[Command],
        session: TmuxSession,
    ) -> tuple[bool, str]:
        for command in commands:
            is_blocking_ptcg = bool(
                command.keystrokes
                and command.keystrokes.endswith("\n")
                and _BLOCKING_PTCG_CMD.search(command.keystrokes)
            )
            try:
                if is_blocking_ptcg:
                    await session.send_keys(
                        command.keystrokes,
                        block=True,
                        max_timeout_sec=self._ptcg_block_timeout_sec,
                    )
                else:
                    await session.send_keys(
                        command.keystrokes,
                        block=False,
                        min_timeout_sec=command.duration_sec,
                    )
            except TimeoutError:
                timeout_val = (
                    self._ptcg_block_timeout_sec
                    if is_blocking_ptcg
                    else command.duration_sec
                )
                return True, self._timeout_template.format(
                    timeout_sec=timeout_val,
                    command=command.keystrokes,
                    terminal_state=self._limit_output_length(
                        await session.get_incremental_output()
                    ),
                )

        return False, self._limit_output_length(await session.get_incremental_output())

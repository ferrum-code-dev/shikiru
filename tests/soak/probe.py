"""The operator reading state through the real CLI while everything else is breaking."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from tests.soak.model import Violation

if TYPE_CHECKING:
    import random

    from tests.soak.arena import Arena


STATUS_COMMAND = "status"
TASK_COMMAND = "task"


class StatusProbe:
    """Reads the project through `status` and one task through `task`; any failure is a finding."""

    def __init__(self, arena: Arena, rng: random.Random) -> None:
        self._arena = arena
        self._rng = rng

    async def check(self) -> list[Violation]:
        reader = self._arena.reader
        assert reader is not None
        tasks = reader.list_tasks()
        commands: list[tuple[str, ...]] = [(STATUS_COMMAND,)]
        if tasks:
            commands.append((TASK_COMMAND, self._rng.choice(tasks).id))
        found: list[Violation] = []
        for command in commands:
            code, stdout, stderr = await self._arena.cli("--json", *command)
            problem = _problem(code, stdout, stderr)
            if problem is not None:
                task_id = command[1] if len(command) > 1 else None
                found.append(Violation(0, task_id, f"{' '.join(command)}: {problem}"))
        return found


def _problem(code: int, stdout: str, stderr: str) -> str | None:
    if code != 0:
        return f"exit {code}: {stderr.strip()[-300:]}"
    try:
        value = json.loads(stdout)
    except json.JSONDecodeError as error:
        return f"output is not JSON: {error}"
    return None if isinstance(value, dict) else "output is not a JSON object"

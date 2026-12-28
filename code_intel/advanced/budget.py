"""A token budget for tool answers: add whole blocks until the next one would not fit.

Tokens are estimated as characters / 4, the usual rule of thumb for English and code; the estimate only has to be
stable, not exact, so answers stay well inside a model's tool-result budget.
"""

from __future__ import annotations

#: Default size of an advanced tool's answer.
DEFAULT_TOKEN_BUDGET = 1500
_CHARS_PER_TOKEN = 4


def estimate_tokens(text: str) -> int:
    return estimate_tokens_for_chars(len(text))


def estimate_tokens_for_chars(characters: int) -> int:
    return (characters + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN


class Budget:
    """Collects blocks of text up to ``tokens``; a block that does not fit is refused whole."""

    def __init__(self, tokens: int = DEFAULT_TOKEN_BUDGET) -> None:
        # Room is kept back for the closing note a caller forces in when it cuts.
        self.limit = max(200, int(tokens)) * _CHARS_PER_TOKEN
        self._reserve = 160
        self._parts: list[str] = []
        self._used = 0
        self.cut = False

    def add(self, block: str) -> bool:
        """Append ``block`` if it fits (leaving room for a closing note); returns whether it did."""
        size = len(block) + 1
        if self._used + size > self.limit - self._reserve:
            self.cut = True
            return False
        self._parts.append(block)
        self._used += size
        return True

    def force(self, block: str) -> None:
        """Append ``block`` regardless (a short closing note: what was cut and how to get it)."""
        self._parts.append(block)
        self._used += len(block) + 1

    def text(self) -> str:
        return "\n".join(self._parts)

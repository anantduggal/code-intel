"""Checkers for the impact oracle, one per language."""

from __future__ import annotations

from typing import Any


def get_checker(name: str, **options: Any) -> Any:
    """Return a checker by name ('pyright', 'tsc')."""
    if name == "pyright":
        from eval.oracle.checkers.pyright import PyrightChecker

        return PyrightChecker(python=options.get("python"), threads=options.get("threads"))
    if name == "tsc":
        from eval.oracle.checkers.tsc import TscChecker

        return TscChecker(typescript=options.get("typescript"), tsconfigs=options.get("tsconfigs"))
    raise ValueError(f"unknown checker {name!r} (available: pyright, tsc)")

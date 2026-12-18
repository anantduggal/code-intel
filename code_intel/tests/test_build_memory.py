"""A CLI build borrows the interpreter's collection settings, including on failure."""

import gc

import pytest

from pipeline.build_memory import build_collection_interval


def test_only_old_graph_scans_are_reduced_and_failure_restores_policy() -> None:
    saved = gc.get_threshold()
    try:
        gc.set_threshold(700, 10, 10)
        with pytest.raises(RuntimeError), build_collection_interval():
            young, middle, old = gc.get_threshold()
            assert (young, middle) == (700, 10)
            if gc.isenabled() and old:
                assert old > 10
            raise RuntimeError("build failed")
        assert gc.get_threshold()[:2] == (700, 10)
        assert gc.get_threshold()[2] in (0, 10)
    finally:
        gc.set_threshold(*saved)


def test_existing_custom_policy_is_respected() -> None:
    saved = gc.get_threshold()
    try:
        gc.set_threshold(900, 15, 20)
        custom = gc.get_threshold()
        with build_collection_interval():
            assert gc.get_threshold() == custom
    finally:
        gc.set_threshold(*saved)

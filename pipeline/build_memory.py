"""Limit repeated scans of the growing graph during a single CLI build."""

import gc
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def build_collection_interval() -> Iterator[None]:
    """Keep short-lived cycle collection active and restore the caller's policy on exit.

    Nodes, edges and lookup tables live through the build. Scanning the oldest
    generation consumed 38 s of a 117 s build and cannot reclaim those objects.
    Space out these scans while the graph is growing. Only adjust the default
    policy, since embedding applications can have a separate memory budget.
    """
    young, middle, old = gc.get_threshold()
    if old != 10 or not gc.isenabled():
        yield
        return
    gc.set_threshold(young, middle, old * 100)
    try:
        yield
    finally:
        gc.set_threshold(young, middle, old)

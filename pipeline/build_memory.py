"""How often Python's collector goes through a graph that nobody can let go yet: while it is built, and in a program that ends with it."""

import gc
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager

#: What is entered while a kept graph is read and its index laid: nothing (``contextlib.nullcontext``), or :func:`set_aside_to_the_end`.
Loading = Callable[[], AbstractContextManager[None]]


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


@contextmanager
def set_aside_to_the_end() -> Iterator[None]:
    """For a program that ends with what is made here, and for no other: nothing gives it back. A graph of a large project is hundreds of thousands
    of new objects, and the collector would go through them again and again while they come: it rests. Once it is on again it would go through all
    of them in each of its three sets, which takes longer than what the rest has saved: so it does not get to see them any more.

    Where a process goes on (a server that makes one review after another), only the collector can free a graph and its index, and it looks at
    what is old when enough that is old has come. What is set aside, or put among the old by hand, does not count for that."""
    gc.disable()
    try:
        yield
    finally:
        gc.freeze()
        gc.enable()

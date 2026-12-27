"""Independent review work that can overlap without sharing mutable results."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextvars import copy_context
from typing import TypeVar

from code_intel.review.children import current

_First = TypeVar("_First")
_Second = TypeVar("_Second")
_Result = TypeVar("_Result")


def together(first: Callable[[], _First], second: Callable[[], _Second]) -> tuple[_First, _Second]:
    """Overlap two independent reads, joining both before the caller mutates the report."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(copy_context().run, second)
        return first(), pending.result()


def meanwhile(call: Callable[[], _Result]) -> Callable[[], _Result]:
    """Start *call* on its own thread now; the function returned waits for its result, or raises what it raised (an
    exit too). For work that needs nothing from what the caller does meanwhile."""
    pool = ThreadPoolExecutor(max_workers=1)
    pending = pool.submit(call)
    pool.shutdown(wait=False)  # the thread ends with the call; nothing else is queued on it
    return pending.result


def in_order(calls: Sequence[Callable[[], _Result]], workers: int) -> list[_Result]:
    """Run *calls* on up to *workers* threads and return their results in the calls' order. A call that raises stops
    the rest: once the failure is seen, the calls not yet started are cancelled (a worker may have taken one more in
    between), the running ones finish, and the error of the first call that failed, in the calls' order, is raised, as
    a loop over them would raise it. The pool starts calls in order, so a call before a failed one has always started.
    One worker runs them one after another on this thread."""
    if workers <= 1 or len(calls) <= 1:
        return [call() for call in calls]
    with ThreadPoolExecutor(max_workers=min(workers, len(calls))) as pool:

        def run(call: Callable[[], _Result]) -> _Result:
            if (children := current.get()) is not None:
                children.check()
            return call()

        futures = [pool.submit(copy_context().run, run, call) for call in calls]
        done, _ = wait(futures, return_when=FIRST_EXCEPTION)
        if any(f.exception() is not None for f in done):
            for f in futures:
                f.cancel()  # only the calls not yet started; the pool's exit waits for the running ones
    for f in futures:
        if not f.cancelled() and (error := f.exception()) is not None:
            raise error
    return [f.result() for f in futures]

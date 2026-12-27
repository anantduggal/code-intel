"""Independent review work that can overlap without sharing mutable results."""

from __future__ import annotations

import os
import selectors
import signal
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, suppress
from contextvars import copy_context
from types import FrameType
from typing import TYPE_CHECKING, TypeVar

from code_intel.review.children import current

if TYPE_CHECKING:
    from concurrent.futures._base import DoneAndNotDoneFutures

_First = TypeVar("_First")
_Second = TypeVar("_Second")
_Result = TypeVar("_Result")


def wait_heard(
    futures: Iterable[Future[_Result]], timeout: float | None = None, return_when: str = ALL_COMPLETED
) -> DoneAndNotDoneFutures[_Result]:
    """Wait on the main thread, waking for a signal even when another thread receives it."""
    if threading.current_thread() is not threading.main_thread() or (timeout is not None and timeout <= 0):
        return wait(futures, timeout, return_when)
    fs = set(futures)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        result, host_wakes = _wait_noting_signals(fs, deadline, return_when)
        if host_wakes:
            return wait(fs, None if deadline is None else max(0, deadline - time.monotonic()), return_when)
        if result is not None:
            return result


def _wait_noting_signals(
    fs: set[Future[_Result]], deadline: float | None, return_when: str
) -> tuple[DoneAndNotDoneFutures[_Result] | None, bool]:
    """Keep raising handlers out of Future locks and descriptor changes, then pass the stop on."""
    handlers = {int(signum): handler for signum in (signal.SIGTERM, signal.SIGINT) if callable(handler := signal.getsignal(signum))}
    received: list[tuple[int, FrameType | None]] = []
    over = False

    def note(signum: int, frame: FrameType | None) -> None:
        if over:
            handlers[signum](signum, frame)
        else:
            received.append((signum, frame))

    def resume_handlers() -> None:
        nonlocal over
        over = True

    try:
        with ExitStack() as restore:
            for signum, handler in handlers.items():
                restore.callback(signal.signal, signum, handler)
            # If a handler raises while another is being restored, any note handler still
            # installed already forwards signals instead of recording them in this closed wait.
            restore.callback(resume_handlers)
            for signum in handlers:
                signal.signal(signum, note)

            read, write = os.pipe()
            previous = -1
            wake: int | None = write
            lock = threading.Lock()

            def finished(_future: Future[_Result]) -> None:
                with lock:
                    if wake is not None:
                        with suppress(BlockingIOError):  # a full pipe already wakes the selector
                            os.write(wake, b"\0")

            try:
                os.set_blocking(read, False)
                os.set_blocking(write, False)
                previous = signal.set_wakeup_fd(write, warn_on_full_buffer=False)
                if previous != -1:
                    return None, True  # the host owns the wakeup fd
                with selectors.DefaultSelector() as ready:
                    ready.register(read, selectors.EVENT_READ)
                    for future in fs:
                        if received:
                            break
                        future.add_done_callback(finished)
                    while not received:
                        result = wait(fs, 0, return_when)
                        if not result.not_done or (return_when == FIRST_COMPLETED and result.done):
                            return result, False
                        if return_when == FIRST_EXCEPTION and any(
                            not future.cancelled() and future.exception() is not None for future in result.done
                        ):
                            return result, False
                        left = None if deadline is None else max(0, deadline - time.monotonic())
                        if left == 0 or not ready.select(left):
                            return wait(fs, 0, return_when), False
                        with suppress(BlockingIOError):
                            os.read(read, 4096)
                return None, False
            finally:
                signal.set_wakeup_fd(previous)
                with lock:
                    wake = None
                os.close(write)
                os.close(read)
    finally:
        for signum, frame in received:
            handlers[signum](signum, frame)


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

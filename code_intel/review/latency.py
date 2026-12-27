"""Independent review work that can overlap without sharing mutable results."""

from __future__ import annotations

import os
import queue
import selectors
import signal
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, suppress
from contextvars import copy_context
from functools import partial
from types import FrameType
from typing import TYPE_CHECKING, ParamSpec, TypeVar

from code_intel.review.children import Children, current, on_its_own
from code_intel.review.scratch import stop_is_heard, stop_waits

if TYPE_CHECKING:
    from concurrent.futures._base import DoneAndNotDoneFutures

_First = TypeVar("_First")
_Second = TypeVar("_Second")
_Result = TypeVar("_Result")
_P = ParamSpec("_P")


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

    def snapshot() -> DoneAndNotDoneFutures[_Result]:
        result = wait(fs, 0, return_when)
        # cancel() calls the wakeup callback before an executor sees the cancellation.
        finished = {future for future in result.not_done if future.done()}
        result.done.update(finished)
        result.not_done.difference_update(finished)
        return result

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
                        result = snapshot()
                        if not result.not_done or (return_when == FIRST_COMPLETED and result.done):
                            return result, False
                        if return_when == FIRST_EXCEPTION and any(
                            not future.cancelled() and future.exception() is not None for future in result.done
                        ):
                            return result, False
                        left = None if deadline is None else max(0, deadline - time.monotonic())
                        if left == 0 or not ready.select(left):
                            return snapshot(), False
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


@contextmanager
def beside(stopped: Children, many: int = 1) -> Iterator[ThreadPoolExecutor]:
    """A thread for a run of the model, or *many*. When the review ends before it, also by a stop, it hears so by *stopped* and is waited for: it ends the model's
    program, and a second stop does not come between."""
    pool = ThreadPoolExecutor(many, initializer=lambda: current.set(stopped))
    try:
        yield pool
    finally:
        with stop_waits():
            stopped.stop()
            pool.shutdown(cancel_futures=True)


@contextmanager
def _threads(many: int) -> Iterator[tuple[ThreadPoolExecutor | DaemonWorkers, Children]]:
    """*many* threads, and what ends the calls on them (:meth:`Children.call`) when the block is left before they are through, also by a stop. On a thread that
    has such a one already, that one ends these, too."""
    if (outer := current.get()) is not None:
        worker_group = DaemonWorkers if threading.current_thread().daemon else ThreadPoolExecutor
        with worker_group(many) as pool:
            yield pool, outer
        return
    stopped = Children()
    with stop_is_heard(), beside(stopped, many) as pool:
        yield pool, stopped


def heard(call: Callable[[Children], _Result]) -> _Result:
    """The result of *call*, which is given the stop that it has to hear: that of this thread, else one of its own. It then has a thread of its own as well, so the
    main thread, where a stop is raised, sleeps in :func:`wait_heard` alone."""
    if (outer := current.get()) is not None:
        return call(outer)
    with _threads(1) as (pool, stopped):
        future = pool.submit(copy_context().run, stopped.call, call, stopped)
        wait_heard([future])
    return future.result()


class DaemonWorkers:
    """A bounded worker group for lookups owned by the review process."""

    def __init__(self, many: int) -> None:
        self._queue: queue.SimpleQueue[tuple[Callable[[], None], Callable[[], bool]] | None] = queue.SimpleQueue()
        self._threads = [threading.Thread(target=self._work, daemon=True) for _ in range(many)]
        self._closing = False
        for thread in self._threads:
            thread.start()

    def submit(self, call: Callable[_P, _Result], /, *args: _P.args, **kwargs: _P.kwargs) -> Future[_Result]:
        if self._closing:
            raise RuntimeError("lookup workers have stopped")
        future: Future[_Result] = Future()

        def run() -> None:
            if not future.set_running_or_notify_cancel():
                return
            try:
                answer = call(*args, **kwargs)
            except BaseException as error:  # noqa: BLE001 -- a Future must deliver task exceptions, including a cooperative stop
                future.set_exception(error)
            else:
                future.set_result(answer)

        self._queue.put((run, future.cancel))
        return future

    def _work(self) -> None:
        while (item := self._queue.get()) is not None:
            item[0]()

    def shutdown(self, *, cancel_futures: bool = False, timeout: float | None = None) -> None:
        if not self._closing:
            self._closing = True
            if cancel_futures:
                with suppress(queue.Empty):
                    while (item := self._queue.get_nowait()) is not None:
                        item[1]()
            for _ in self._threads:
                self._queue.put(None)
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in self._threads:
            thread.join(None if deadline is None else max(0, deadline - time.monotonic()))

    def __enter__(self) -> DaemonWorkers:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.shutdown()


def together(first: Callable[[], _First], second: Callable[[], _Second]) -> tuple[_First, _Second]:
    """Overlap two independent reads, joining both before the caller mutates the report. At a stop nobody waits for *second*, which can be a long walk."""
    pending = on_its_own(partial(copy_context().run, second))
    try:
        one = first()
    except Exception:
        wait_heard([pending])
        raise
    wait_heard([pending])
    return one, pending.result()


@contextmanager
def meanwhile(call: Callable[[], _Result]) -> Iterator[Callable[[], _Result]]:
    """Start *call* on its own thread now; the function given waits for its result, or raises what it raised (an
    exit too). For work that needs nothing from what the caller does meanwhile. When the block is left before it is through, nobody wants it any more, and it ends."""
    with _threads(1) as (pool, stopped):
        future = pool.submit(copy_context().run, stopped.call, call)

        def result() -> _Result:
            wait_heard([future])
            return future.result()

        yield result


def all_at_once(calls: Sequence[Callable[[], _Result]], workers: int) -> list[Future[_Result]]:
    """Run *calls* on up to *workers* threads to the end of each, whether others fail or not."""
    with _threads(workers) as (pool, stopped):
        futures = [pool.submit(copy_context().run, stopped.call, call) for call in calls]
        wait_heard(futures)
    return futures


def in_order(calls: Sequence[Callable[[], _Result]], workers: int) -> list[_Result]:
    """Run *calls* on up to *workers* threads and return their results in the calls' order. A call that raises stops
    the rest: once the failure is seen, the calls not yet started are cancelled (a worker may have taken one more in
    between), the running ones finish, and the error of the first call that failed, in the calls' order, is raised, as
    a loop over them would raise it. The pool starts calls in order, so a call before a failed one has always started.
    One worker runs them one after another on this thread."""
    if workers <= 1 or len(calls) <= 1:
        return [call() for call in calls]
    with _threads(min(workers, len(calls))) as (pool, stopped):
        futures = [pool.submit(copy_context().run, stopped.call, call) for call in calls]
        done, _ = wait_heard(futures, return_when=FIRST_EXCEPTION)
        if any(f.exception() is not None for f in done):
            wait_heard([f for f in futures if not f.cancel()])  # only the calls not yet started are cancelled; the running ones finish
    for f in futures:
        if not f.cancelled() and (error := f.exception()) is not None:
            raise error
    return [f.result() for f in futures]

"""The child processes of one graph review and the stop they share."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TypeVar

from code_intel.review.scratch import stop_waits

_T = TypeVar("_T")

current: ContextVar[Children | None] = ContextVar("review_children", default=None)


class Children:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._stopped = False
        self._scratch_users = 0
        self._git: dict[subprocess.Popen[bytes], bool] = {}

    def call(self, work: Callable[..., _T], *args: object) -> _T:
        self.check()
        token = current.set(self)
        try:
            return work(*args)
        finally:
            current.reset(token)

    def is_set(self) -> bool:
        with self._lock:
            return self._stopped

    def check(self) -> None:
        if self.is_set():
            raise SystemExit

    def git(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None,
        env: Mapping[str, str] | None,
        stdin: int | None,
        stderr: int,
    ) -> subprocess.Popen[bytes]:
        with self._lock:
            if self._stopped:
                raise SystemExit
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=stderr, process_group=0)
            self._git[proc] = False
            return proc

    def model(self, start: Callable[[], subprocess.Popen[bytes]]) -> subprocess.Popen[bytes]:
        with self._lock:
            if self._stopped:
                raise SystemExit
            return start()

    def forget(self, proc: subprocess.Popen[bytes]) -> None:
        with self._lock:
            self._git.pop(proc, None)

    def kill_git(self, proc: subprocess.Popen[bytes]) -> None:
        """Signal an owned group once, including when EOF concurrently makes a reader drop it."""
        with self._lock:
            self._kill_git(proc)

    def _kill_git(self, proc: subprocess.Popen[bytes]) -> None:
        if self._git.get(proc) is False:
            kill_group(proc)
            self._git[proc] = True

    def stop(self) -> None:
        refusal: PermissionError | None = None
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._changed.notify_all()
            for proc in self._git:
                try:
                    self._kill_git(proc)
                except PermissionError as error:
                    if refusal is None:
                        refusal = error
        if refusal is not None:
            raise refusal

    @contextmanager
    def using_scratch(self) -> Iterator[None]:
        """Keep shutdown waiting until the owner has removed its scratch directory."""
        with self._lock:
            if self._stopped:
                raise SystemExit
            self._scratch_users += 1
        try:
            yield
        finally:
            with self._lock:
                self._scratch_users -= 1
                self._changed.notify_all()

    def wait_for_scratch(self) -> None:
        with self._lock:
            self._changed.wait_for(lambda: self._scratch_users == 0)

    def __enter__(self) -> Children:
        return self

    def __exit__(self, *_exc: object) -> None:
        with stop_waits():
            try:
                self.stop()
            finally:
                with self._lock:
                    # Waiting for a group that refused the signal could block shutdown.
                    processes = tuple(proc for proc, signalled in self._git.items() if signalled)
                for proc in processes:
                    proc.wait()
                    self.forget(proc)

    def wait_for_model(self, proc: subprocess.Popen[bytes], left: Callable[[], float]) -> bool:
        """Wait on a process exit, a changing review clock, or the same stop as the Git workers."""

        def ended() -> None:
            proc.wait()
            with self._lock:
                self._changed.notify_all()

        watcher = threading.Thread(target=ended, daemon=True)
        watcher.start()
        while True:
            seconds = left()
            with self._lock:
                if self._stopped or proc.returncode is not None:
                    return not self._stopped
                if seconds <= 0:
                    return False
                self._changed.wait(min(seconds, 2.0))

    def wait_for(self, call: Callable[[], _T]) -> _T:
        """The result of *call* (:func:`on_its_own`): at the stop nobody waits for it any more."""

        def ended(_result: Future[_T]) -> None:
            with self._lock:
                self._changed.notify_all()

        result = on_its_own(call)
        result.add_done_callback(ended)
        with self._lock:
            self._changed.wait_for(lambda: self._stopped or result.done())
        self.check()
        return result.result()

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._changed.wait_for(lambda: self._stopped, seconds)
        self.check()


def on_its_own(call: Callable[[], _T]) -> Future[_T]:
    """*call* on a thread that the process does not wait for at its end: for what holds nothing that has to be given back, and cannot hear a stop."""
    result = Future[_T]()

    def run() -> None:
        try:
            result.set_result(call())
        except BaseException as exc:  # noqa: BLE001 -- for who waits
            result.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return result


def end_if_stopped() -> None:
    """For each step of a long walk: on a thread nothing else ends it when the review is stopped."""
    if (children := current.get()) is not None:
        children.check()


def kill_group(proc: subprocess.Popen[bytes], signum: signal.Signals = signal.SIGKILL) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signum)
    except ProcessLookupError:
        pass
    except PermissionError:
        if proc.poll() is not None:
            return
        # Darwin can hide a dying leader from getpgid before waitpid can reap it.
        try:
            os.getpgid(proc.pid)
        except ProcessLookupError:
            return
        raise


def start_git(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    stdin: int | None = None,
    stderr: int = subprocess.PIPE,
) -> subprocess.Popen[bytes]:
    if (children := current.get()) is not None:
        return children.git(argv, cwd=cwd, env=env, stdin=stdin, stderr=stderr)
    return subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=stderr)


def run_git(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    input: bytes | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[bytes]:
    children = current.get()
    if children is None:
        return subprocess.run(argv, cwd=cwd, env=env, input=input, timeout=timeout, capture_output=True, check=False)
    proc = children.git(argv, cwd=cwd, env=env, stdin=subprocess.PIPE if input is not None else None, stderr=subprocess.PIPE)
    try:
        with proc:
            try:
                stdout, stderr = proc.communicate(input, timeout)
            except BaseException:
                children.kill_git(proc)
                raise
        children.check()
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
    finally:
        children.forget(proc)

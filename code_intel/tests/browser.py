"""Chrome or Chromium without a window, for tests of the explorer: open a page, wait for something on it, click, read it."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from contextlib import ExitStack, suppress
from pathlib import Path
from types import TracebackType
from typing import Any

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect
from websockets.sync.connection import Connection

_NAMES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
PROGRAM = next((found for name in _NAMES if (found := shutil.which(name))), None)
WAIT_S = 30


class Browser:
    """One browser with a profile of its own, ended with the ``with`` block."""

    def __init__(self, profile: Path) -> None:
        assert PROGRAM, "no Chrome or Chromium here"
        flags = ["--headless=new", "--no-first-run", "--disable-extensions"]
        # Without them Chrome on a Mac asks for the keychain of whoever runs the tests, and with another HOME there is none: a window
        # stands on the screen, and the browser waits for it.
        flags += ["--use-mock-keychain", "--password-store=basic"]
        flags += ["--remote-debugging-port=0", f"--user-data-dir={profile}", *(["--no-sandbox"] if os.getenv("CI") else [])]
        self._log = profile.with_suffix(".log")
        with self._log.open("wb") as log:
            self._process = subprocess.Popen([PROGRAM, *flags, "about:blank"], stdout=subprocess.DEVNULL, stderr=log)
        self._last = 0

    def __enter__(self) -> Browser:
        with ExitStack() as stack:  # whatever fails from here on, the browser is ended
            stack.callback(self._end)
            until = time.monotonic() + WAIT_S
            while not (at := [line.split()[-1] for line in self._said().splitlines() if line.startswith("DevTools listening on ")]):
                assert self._process.poll() is None and time.monotonic() < until, f"the browser did not start: {self._said()[-2000:]}"
                time.sleep(0.05)
            self._socket: Connection = stack.enter_context(connect(at[0], max_size=None))
            stack.callback(self._close)
            self._open = stack.pop_all()
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None) -> None:
        self._open.close()

    def _close(self) -> None:
        """Ask it to close itself, while the connection is open: on a Mac each start makes a copy of the whole app, and a browser that is ended from
        outside leaves it there."""
        with suppress(ConnectionClosed, TimeoutError, subprocess.TimeoutExpired):  # one that is gone or hangs is ended by ``_end``
            self.send("Browser.close")
            self._process.wait(WAIT_S)

    def _end(self) -> None:
        self._process.terminate()
        try:
            self._process.wait(WAIT_S)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(WAIT_S)

    def _said(self) -> str:
        return self._log.read_text(encoding="utf-8", errors="replace")

    def send(self, method: str, session: str | None = None, **params: Any) -> dict[str, Any]:
        """One command of the DevTools protocol and its answer."""
        self._last += 1
        self._socket.send(json.dumps({"id": self._last, "method": method, "params": params, **({"sessionId": session} if session else {})}))
        while True:
            answer = json.loads(self._socket.recv(timeout=WAIT_S))
            if answer.get("id") == self._last:
                assert "error" not in answer, f"{method}: {answer['error']}"
                return answer["result"]

    def open(self, url: str, width: int = 1200, height: int = 800) -> Page:
        """A new page of this size at *url*."""
        target = self.send("Target.createTarget", url="about:blank")["targetId"]
        page = Page(self, target, self.send("Target.attachToTarget", targetId=target, flatten=True)["sessionId"])
        page.resize(width, height)
        self.send("Page.navigate", page.session, url=url)
        return page


class Page:
    """An open page."""

    def __init__(self, browser: Browser, target: str, session: str) -> None:
        self._browser, self._target, self.session = browser, target, session

    def resize(self, width: int, height: int) -> None:
        self._browser.send(
            "Emulation.setDeviceMetricsOverride", self.session, width=width, height=height, deviceScaleFactor=1, mobile=False
        )

    def close(self) -> None:
        """A page that stays open goes on drawing its scene."""
        self._browser.send("Target.closeTarget", targetId=self._target)

    def js(self, expression: str) -> Any:
        """The value of a JavaScript expression on the page."""
        said = self._browser.send("Runtime.evaluate", self.session, expression=expression, awaitPromise=True, returnByValue=True)
        assert "exceptionDetails" not in said, said["exceptionDetails"]
        return said["result"].get("value")

    def text(self, selector: str = "body") -> str:
        """What a person reads in that part of the page, with single spaces; "" where there is no such part."""
        return " ".join((self.js(f"document.querySelector({json.dumps(selector)})?.innerText") or "").split())

    def until(self, expression: str) -> None:
        """Wait until the JavaScript *expression* is true."""
        end = time.monotonic() + WAIT_S
        while not self.js(f"!!({expression})"):
            assert time.monotonic() < end, f"never true: {expression}\n{self.text()[:3000]}"
            time.sleep(0.05)

    def click(self, name: str, selector: str = "body *") -> None:
        """Click the innermost element of *selector* whose whole text is *name*, as a mouse does it."""
        found = f"[...document.querySelectorAll({json.dumps(selector)})].filter((e) => e.innerText?.trim() === {json.dumps(name)}).at(-1)"
        self.until(found)
        at = self.js(
            f"(() => {{ const e = {found}; e.scrollIntoView({{ block: 'center' }}); const r = e.getClientRects()[0]; return [r.x + r.width / 2, r.y + r.height / 2]; }})()"
        )
        for kind in ("mousePressed", "mouseReleased"):
            self._browser.send("Input.dispatchMouseEvent", self.session, type=kind, x=at[0], y=at[1], button="left", clickCount=1)

    def type(self, text: str) -> None:
        """Type into what has the focus; a line feed is the Enter key."""
        for part in re.split(r"(\n)", text):
            if part == "\n":
                for kind in ("keyDown", "keyUp"):
                    self._browser.send(
                        "Input.dispatchKeyEvent", self.session, type=kind, key="Enter", code="Enter", text="\r", windowsVirtualKeyCode=13
                    )
            elif part:
                self._browser.send("Input.insertText", self.session, text=part)

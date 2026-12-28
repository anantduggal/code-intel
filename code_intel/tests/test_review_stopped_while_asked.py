"""A review that is stopped while it asks a model, as by a CI job that is cancelled: nothing that was asked goes on, and nothing new is asked."""

from __future__ import annotations

import contextlib
import http.server
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from code_intel.review.around import GRACE
from code_intel.tests.test_review_scratch import wait_for_snapshot_deletion

HERE = Path(__file__).resolve().parents[2]
#: codex and claude, played. Each question is a file named after who was asked and by which process; one with *hangs* in it is never answered, or fails.
PLAYED = r"""
import json, os, signal, sys
name, asked, hangs = os.path.basename(sys.argv[0]), os.environ["CODE_INTEL_TEST_ASKED"], os.environ["CODE_INTEL_TEST_HANGS"]
if sys.argv[1:2] in (["features"], ["login"], ["debug"], ["--version"]):
    print("shell_tool stable false\nview_image stable false" if "features" in sys.argv else "{}")
    sys.exit()
question = sys.stdin.read()
open(os.path.join(asked, f"{name}-{os.getpid()}"), "w").close()
if hangs in question:
    open(os.path.join(asked, f"{name}-{os.getpid()}"), "w").write("hangs")
    signal.pause() if os.environ["CODE_INTEL_TEST_FAILS"] == "" else sys.exit(1)
found = {"path": "pay.py", "line": 2, "what": f"It adds no more, says {os.getpid()}.", "severity": "high", "confidence": 9, "evidence": ["pay.py:2"]}
said = json.dumps({"verdict": "bug", "issues": [found]})
if name == "codex":
    open(sys.argv[sys.argv.index("-o") + 1], "w").write(said)
else:
    print(json.dumps({"result": said, "is_error": False, "stop_reason": "end_turn", "usage": {}}))
"""
AGENT, UNIT, WHOLE, CHECK, FIXES = "You are an agent", "You review ONE unit", "## Diff", "You check one finding", "how it comes about"
STOPS = {  # the options, which question hangs, how many of it are asked at once, and the signals: of a CI job that is cancelled, or Ctrl-C
    "codex as an agent": (["--backend", "codex"], AGENT, 1, [signal.SIGTERM]),
    "codex as an agent, ctrl-c twice": (["--backend", "codex"], AGENT, 1, [signal.SIGINT] * 2),
    "two answers of codex": (["--backend", "codex", "--draws", "2"], WHOLE, 2, [signal.SIGTERM]),
    "two answers of codex, ctrl-c": (["--backend", "codex", "--draws", "2"], WHOLE, 2, [signal.SIGINT]),
    "one answer of claude": (["--backend", "claude", "--draws", "1"], WHOLE, 1, [signal.SIGTERM]),
    "two answers over the net": (["--backend", "api", "--draws", "2"], WHOLE, 2, [signal.SIGTERM]),
    "two answers over the net, ctrl-c": (["--backend", "api", "--draws", "2"], WHOLE, 2, [signal.SIGINT]),
    "eight units, six at once": (["--backend", "codex", "--units", "--units-only"], UNIT, 6, [signal.SIGTERM]),
    "the pause before a unit is asked again": (["--backend", "codex", "--units", "--units-only"], UNIT, 6, [signal.SIGTERM]),
    "units beside the whole change": (["--backend", "claude", "--units", "--draws", "1"], "e", 7, [signal.SIGTERM]),
    "the checks by the other model": (["--backend", "claude", "--units", "--units-only", "--checker", "codex"], CHECK, 6, [signal.SIGTERM]),
    "the fixes": (["--backend", "codex", "--quick"], FIXES, 1, [signal.SIGTERM]),
}


class _Service(http.server.BaseHTTPRequestHandler):
    """The API, played: it takes the question and does not answer."""

    asked: Path

    def do_GET(self) -> None:
        self.send_error(404)

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["content-length"]))
        (self.asked / f"api-{threading.get_ident()}").write_text("hangs")
        self.rfile.read(1)  # until whoever asked hangs up

    def log_message(self, *_args: object) -> None:
        pass


@pytest.mark.parametrize(("options", "hangs", "many", "signals"), STOPS.values(), ids=STOPS)
def test_nothing_that_a_stopped_review_asked_goes_on(git_repo, tmp_path, request, options, hangs, many, signals):
    """The programs went on, on the user's account, and their folders stayed; or the review waited until each was through."""
    repo = git_repo("shop")
    functions = "".join(f"def pay_{n}(a, b):\n    return a + b\n\n\n" for n in range(8))
    repo.write("pay.py", functions)
    repo.commit("pay")
    repo.write("pay.py", functions.replace("+", "-"))
    repo.commit("pay less")
    bins, asked, temp = (tmp_path / name for name in ("bin", "asked", "temp"))
    for folder in (bins, asked, temp):
        folder.mkdir()
    for name in ("codex", "claude"):
        (bins / name).write_text(f"#!{sys.executable}\n{PLAYED}")
        (bins / name).chmod(0o755)
    if "api" in options:
        pytest.importorskip("anthropic")
    service = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type("Service", (_Service,), {"asked": asked}))
    service.daemon_threads = True
    threading.Thread(target=service.serve_forever, daemon=True).start()
    fails = "asked again" in request.node.name
    env = os.environ | {
        "PATH": f"{bins}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(HERE),
        "TMPDIR": str(temp),
        "CODEX_HOME": str(tmp_path / "home"),
        "CODEX_API_KEY": "made-up",
        "ANTHROPIC_API_KEY": "made-up",
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{service.server_address[1]}",
        "CODE_INTEL_TEST_ASKED": str(asked),
        "CODE_INTEL_TEST_HANGS": hangs,
        "CODE_INTEL_TEST_FAILS": "yes" if fails else "",
    }
    argv = [sys.executable, "-P", "-m", "code_intel.cli", "review", "HEAD~1..HEAD", "--no-description", *options]
    argv += [] if "--checker" in options or "--quick" in options or hangs == AGENT else ["--checker", "none"]
    said = tmp_path / "said"
    with said.open("w") as out:
        review = subprocess.Popen(argv, cwd=repo.path, env=env, stdout=out, stderr=out)
    pids: list[int] = []
    by = time.monotonic() + 60
    try:
        while len(waiting := [path for path in asked.iterdir() if path.read_text()]) < many:
            assert review.poll() is None and time.monotonic() < by, said.read_text()
            time.sleep(0.02)
        pids = [int(path.name.split("-")[1]) for path in waiting if not path.name.startswith("api")]
        before = sorted(asked.iterdir())
        for n, signum in enumerate(signals):
            time.sleep(n / 10)  # the second one comes while the review ends what it asked
            review.send_signal(signum)
        assert review.wait(GRACE) == (143 if signals[0] == signal.SIGTERM else 1), said.read_text()
        for pid in pids:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        assert sorted(asked.iterdir()) == before  # no unit that waited for its turn, no second try, no other model in its place
        wait_for_snapshot_deletion(temp)
        assert list(temp.iterdir()) == []
    finally:
        service.shutdown()
        service.server_close()
        review.kill()
        review.wait()
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

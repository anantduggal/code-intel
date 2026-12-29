"""The tests run on five machines at once (.github/scripts/test_parts.py): each file on one of them, and a check that says when one was left out."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("test_parts", ROOT / ".github" / "scripts" / "test_parts.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


parts = _load()
TOOK = {f"code_intel/tests/test_{n}.py": float(n) for n in range(1, 41)}


def _run(folder: Path, given: dict[int, list[str]], red: int | None = None, attempt: int = 1) -> None:
    """What the parts leave behind: each reports what it was given, through pytest's own report. *red*: this one never got to its end."""
    for n, files in given.items():
        if n == red:
            continue
        cases = "".join(f'<testcase classname="{f[:-3].replace("/", ".")}" name="test_a[{f}]" file="{f}" time="1.5"/>' for f in files)
        (folder / f"{n}.xml").write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>")
        name = f"part-3.13-{n}-{attempt}"
        (folder / name).mkdir()
        parts.main(["report", str(folder / f"{n}.xml"), str(folder / name / f"{name}.json"), *files])


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for f in TOOK:
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text("x" * 100)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _gather(repo: Path, capsys) -> tuple[int, list[str]]:
    capsys.readouterr()
    code = parts.main(["gather", "5", str(repo), str(repo / "seconds.json")])
    return code, [line.removeprefix("::error::") for line in capsys.readouterr().out.splitlines() if line.startswith("::error::")]


def test_each_file_goes_to_one_part_and_the_parts_are_even_and_begin_with_their_longest() -> None:
    given = parts.divide(TOOK, 5)
    assert sorted(f for files in given for f in files) == sorted(TOOK)
    sums = [sum(TOOK[f] for f in files) for files in given]
    assert max(sums) - min(sums) <= 5 and sum(sums) == sum(TOOK.values())
    assert all(files == sorted(files, key=lambda f: -TOOK[f]) for files in given)


def test_a_file_that_no_run_has_seen_counts_by_its_size() -> None:
    size = {"old.py": 1000, "older.py": 3000, "new.py": 2000}.__getitem__
    assert parts.weights(["old.py", "older.py", "new.py"], {"old.py": 5.0, "older.py": 15.0, "gone.py": 99.0}, size) == {
        "old.py": 5.0,
        "older.py": 15.0,
        "new.py": 10.0,
    }
    assert parts.weights(["old.py", "new.py"], {}, size) == {"old.py": 1000, "new.py": 2000}


def test_five_green_parts_of_one_division_are_a_whole_run_and_leave_the_seconds(repo: Path, capsys) -> None:
    _run(repo, dict(enumerate(parts.divide(TOOK, 5), 1)))
    assert _gather(repo, capsys) == (0, [])
    assert json.loads((repo / "seconds.json").read_text()) == dict.fromkeys(TOOK, 1.5)


def test_two_parts_that_were_divided_by_other_seconds_are_no_whole_run(repo: Path, capsys) -> None:
    given, other = parts.divide(TOOK, 5), parts.divide({f: s % 7 + 1 for f, s in TOOK.items()}, 5)
    _run(repo, {1: other[0], **dict(enumerate(given[1:], 2))})
    code, said = _gather(repo, capsys)
    twice, never = set(other[0]) - set(given[0]), set(given[0]) - set(other[0])
    assert (
        code == 1
        and twice
        and sorted(said) == sorted([f"{f} was given to 2 parts" for f in twice] + [f"{f} was given to no part" for f in never])
    )


def test_a_part_that_never_ended_a_new_file_and_one_that_is_gone_are_named(repo: Path, capsys) -> None:
    given = dict(enumerate(parts.divide(TOOK, 5), 1))
    _run(repo, given, red=3)
    (repo / "code_intel/tests/test_new.py").write_text("")
    (repo / given[1][0]).unlink()
    code, said = _gather(repo, capsys)
    assert code == 1
    assert "part 3 left no report: it was cancelled, or ended before its tests did" in said
    assert (
        "code_intel/tests/test_new.py was given to no part" in said
        and f"{given[1][0]} was given to a part, and the repository has no such file" in said
    )


def test_of_two_attempts_each_part_counts_by_its_last(repo: Path, capsys) -> None:
    given, again = (dict(enumerate(parts.divide({f: weight(s) for f, s in TOOK.items()}, 5), 1)) for weight in (float, lambda s: s % 7 + 1))
    _run(repo, given, red=3, attempt=9)
    _run(repo, {3: given[3]}, attempt=10)  # "Re-run failed jobs"
    assert _gather(repo, capsys) == (0, [])
    _run(repo, {n: files for n, files in again.items() if n != 5}, attempt=11)  # "Re-run all jobs": other seconds, another division
    assert again != given and _gather(repo, capsys)[0] == 1  # part 5 has only its old report, of the other division
    _run(repo, {5: again[5]}, attempt=12)
    assert _gather(repo, capsys) == (0, [])


def test_a_partial_owner_rerun_uses_one_snapshot_even_when_timing_data_has_changed(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = repo / ".github" / "scripts" / "owner-test-centiseconds.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text(json.dumps({file: int(seconds) for file, seconds in TOOK.items()}))
    exported = repo / "env"
    monkeypatch.setenv("GITHUB_ENV", str(exported))

    def plan(part: int) -> tuple[str, list[str]]:
        exported.write_text("")
        assert parts.main(["owner-part", "5", str(part)]) == 0
        env = dict(line.split("=", 1) for line in exported.read_text().splitlines())
        return env["TEST_PLAN"], env["TEST_FILES"].split()

    def report(part: int, attempt: int) -> None:
        digest, files = plan(part)
        monkeypatch.setenv("TEST_PLAN", digest)
        _run(repo, {part: files}, attempt=attempt)

    def gather() -> tuple[int, str]:
        capsys.readouterr()
        code = parts.main(["gather-owner", "5", str(repo), str(repo / "seconds.json")])
        return code, capsys.readouterr().out

    for part in range(1, 6):
        report(part, 1)
    expected = snapshot.read_text()
    report(1, 2)
    assert gather()[0] == 0

    snapshot.write_text("{}")  # simulate one runner seeing only sizes while the pinned runs used timings
    report(1, 3)
    snapshot.write_text(expected)
    red, output = gather()
    assert red == 1 and "part 1 used a different timing snapshot or assignment" in output
    assert "was given to no part" in output and "was given to 2 parts" in output
    report(1, 4)
    assert gather()[0] == 0


def test_owner_proof_rejects_swapped_reports_even_when_every_file_would_be_counted(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = repo / ".github" / "scripts" / "owner-test-centiseconds.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text(json.dumps({file: int(seconds) for file, seconds in TOOK.items()}))
    exported = repo / "env"
    monkeypatch.setenv("GITHUB_ENV", str(exported))
    assert parts.main(["owner-part", "5", "1"]) == 0
    env = dict(line.split("=", 1) for line in exported.read_text().splitlines())
    monkeypatch.setenv("TEST_PLAN", env["TEST_PLAN"])
    given = parts.divide(TOOK, 5)
    given[0], given[1] = given[1], given[0]
    _run(repo, dict(enumerate(given, 1)))
    assert _gather(repo, capsys) == (0, [])
    assert parts.main(["gather-owner", "5", str(repo), str(repo / "seconds.json")]) == 1
    text = capsys.readouterr().out
    assert all(f"part {part} used a different timing snapshot or assignment" in text for part in (1, 2))


def test_the_files_are_those_that_pytest_finds(repo: Path) -> None:
    (repo / "code_intel/tests/cart_test.py").write_text("")  # its second pattern, ``*_test.py``
    (repo / "code_intel/tests/cart_fixture.py").write_text("")
    assert parts.files_of(repo) == sorted([*TOOK, "code_intel/tests/cart_test.py"])


def test_a_part_runs_its_own_files_alone_in_the_order_given() -> None:
    def collected(*names: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "TEST_FILES": " ".join(names)}
        command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-n0", "-p", "no:cacheprovider", "code_intel/tests"]
        return subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, check=False)

    names = ["code_intel/tests/test_reexport_map.py", "code_intel/tests/test_dogfood.py"]  # not as the folder has them
    lines = [line.partition("::")[0] for line in collected(*names).stdout.splitlines() if "::" in line]
    assert list(dict.fromkeys(lines)) == names
    left = collected(names[1], "code_intel/tests/test_gone.py", "eval/dogfood.py")  # one is not there, pytest never comes to the other
    assert left.returncode != 0 and all(
        f"{ROOT / name}" in left.stdout + left.stderr for name in ("code_intel/tests/test_gone.py", "eval/dogfood.py")
    )


def test_the_seconds_come_from_the_newest_commit_of_main_that_left_some() -> None:
    def zipped(seconds: dict[str, float]) -> bytes:
        with zipfile.ZipFile(whole := io.BytesIO(), "w") as archive:
            archive.writestr("test-seconds.json", json.dumps(seconds))
        return whole.getvalue()

    def left(number: int, sha: str, expired: bool = False) -> dict:
        return {"id": number, "expired": expired, "workflow_run": {"id": 100 + number, "head_sha": sha}}

    replies = {
        "/repos/o/r/commits?sha=main&per_page=100": json.dumps([{"sha": s} for s in ("newest", "gone", "before", "old")]).encode(),
        "/repos/o/r/actions/artifacts?name=test-seconds&per_page=100": json.dumps(
            {"artifacts": [left(5, "of-a-branch"), left(4, "gone", expired=True), left(3, "before"), left(2, "before"), left(1, "old")]}
        ).encode(),
        "/repos/o/r/actions/artifacts/3/zip": zipped({"code_intel/tests/test_a.py": 2.5}),
    }
    assert parts.seconds_of_main(replies.__getitem__, "o/r") == ({"code_intel/tests/test_a.py": 2.5}, "run 103 of before")
    replies["/repos/o/r/actions/artifacts?name=test-seconds&per_page=100"] = b'{"artifacts": []}'
    assert parts.seconds_of_main(replies.__getitem__, "o/r") == ({}, "")


def test_the_token_stays_with_github_when_an_artifact_lies_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other host refuses a request that has a token beside its own signature, and it is none of its business."""
    asked: list[tuple[str, str | None]] = []

    class Hosts(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append((self.path, self.headers["Authorization"]))
            self.send_response(302 if self.path == "/zip" else 200)
            self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write(b"" if self.path == "/zip" else b"the file")

        def log_message(self, format: str, *args: object) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Hosts) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setattr(parts, "API", f"http://127.0.0.1:{server.server_port}")
        assert parts._get("secret")("/zip") == b"the file"
        server.shutdown()
    assert asked == [("/zip", "Bearer secret"), ("/elsewhere", None)]


def test_without_github_the_files_are_divided_by_size(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    for name, value in {"GH_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "GITHUB_OUTPUT": str(repo / "output")}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(parts, "API", "http://127.0.0.1:9")  # nobody listens
    assert parts.main(["divide", "5"]) == 0
    given = json.loads((repo / "output").read_text().removeprefix("parts="))
    assert list(given) == ["1", "2", "3", "4", "5"] and sorted(" ".join(given.values()).split()) == sorted(TOOK)
    assert "::warning::" in capsys.readouterr().out


def test_pytests_own_report_names_each_file_and_test(tmp_path: Path) -> None:
    report = tmp_path / "tests.xml"
    report.write_text(
        '<testsuites><testsuite><testcase classname="code_intel.tests.test_a.TestCart" name="test_b[x/y]" file="code_intel/tests/test_a.py" time="0.5"/>'
        '<testcase classname="code_intel.tests.test_a" name="test_c" file="code_intel/tests/test_a.py" time="0.25"><skipped/></testcase></testsuite></testsuites>'
    )
    assert parts.read_report(report) == (
        {"code_intel/tests/test_a.py": 0.75},
        {"code_intel/tests/test_a.py::TestCart::test_b[x/y]": 0.5, "code_intel/tests/test_a.py::test_c": 0.25},
    )

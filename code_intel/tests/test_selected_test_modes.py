"""The review CLI only runs host pytest when the user explicitly asks for it."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from importlib.metadata import distribution

import pytest
from click.testing import CliRunner
from packaging.requirements import Requirement

from code_intel.qa import test_runs
from code_intel.review import sandbox
from code_intel.review.cli import review_command
from code_intel.review.engine import review


def _bundle_pytest(root):
    """Stock Python has no pytest. Copy the locked sources into the synthetic project only."""
    pending = {"pytest"}
    seen = set()
    while pending:
        name = pending.pop()
        seen.add(name)
        dist = distribution(name)
        for req in map(Requirement, dist.requires or ()):
            if req.name not in seen and (req.marker is None or req.marker.evaluate()):
                pending.add(req.name)
        for file in dist.files or ():
            if file.suffix == ".py" and not file.is_absolute() and ".." not in file.parts:
                dest = root / file
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file.locate(), dest)


def _change(git_repo, *, commit=True, bundle_pytest=False, layout="", tests=None):
    repo = git_repo("lib")
    if bundle_pytest:
        _bundle_pytest(repo.path)
    repo.write(layout + "lib/__init__.py", "")
    repo.write(layout + "lib/geometry.py", "def area(w, h):\n    return w * h\n")
    repo.write("tests/test_geometry.py", tests or "from lib.geometry import area\n\n\ndef test_area():\n    assert area(2, 3) == 6\n")
    repo.commit("initial")
    repo.write(layout + "lib/geometry.py", "def area(w, h):\n    return w + h\n")
    if commit:
        repo.commit("change")
    return repo


def _invoke(repo, *args, commit=True):
    span = ["HEAD~1..HEAD"] if commit else []
    return CliRunner().invoke(review_command, [*span, "--repo", str(repo.path), "--format", "json", "--no-cache", "--no-model", *args])


def test_sandbox_without_image_continues_review_and_never_starts_host_pytest(git_repo, monkeypatch):
    repo = _change(git_repo)
    calls = []
    real = subprocess.Popen

    def observe(cmd, *args, **kwargs):
        if "pytest" in cmd or any(str(arg).startswith("_ci_trace_") for arg in cmd):
            calls.append(cmd)
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    result = _invoke(repo, "--run-tests")
    assert result.exit_code == 0, result.output
    assert not calls
    report = json.loads(result.stdout)
    assert not any(f["rule"] == "test-regression" for f in report["findings"])
    assert any("did not run" in note.lower() and "--test-image" in note for note in report["notes"])


def test_local_mode_has_own_working_copy_and_clean_environment(git_repo, monkeypatch):
    repo = _change(git_repo, commit=False)
    monkeypatch.setenv("CI_TEST_PARENT_MARKER", "fixture")
    repo.write(
        "tests/test_geometry.py",
        """import os
from pathlib import Path
from lib.geometry import area


def test_area():
    Path("only-in-copy").write_text("marker")
    assert "CI_TEST_PARENT_MARKER" not in os.environ
    assert area(2, 3) == 6
""",
    )
    result = _invoke(repo, "--run-tests-here", "--test-python", sys.executable, commit=False)
    assert result.exit_code == 0, result.output
    assert not (repo.path / "only-in-copy").exists()
    failures = [f for f in json.loads(result.stdout)["findings"] if f["rule"] == "test-regression"]
    assert len(failures) == 1 and "assert 5 == 6" in failures[0]["message"]
    assert result.stderr


@pytest.mark.parametrize("layout", ["", "src/"], ids=["root", "src"])
def test_child_interpreter_uses_the_reviewed_copy(git_repo, layout):
    repo = _change(
        git_repo,
        layout=layout,
        tests="""import subprocess
import sys
from lib.geometry import area


def test_area(tmp_path):
    assert area(2, 3)
    cmd = [sys.executable, "-c", "from lib.geometry import area; print(area(2, 3))"]
    result = int(subprocess.check_output(cmd, cwd=tmp_path, text=True, timeout=10))
    assert result == 6
""",
    )
    result = _invoke(repo, "--run-tests-here")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert any(f["rule"] == "test-regression" and "assert 5 == 6" in f["message"] for f in report["findings"]), report["notes"]


@pytest.mark.parametrize("extra", ["exit", "many"])
def test_other_output_cannot_hide_a_regression(git_repo, extra):
    setup = 'import atexit\natexit.register(print, "goodbye")\n' if extra == "exit" else ""
    repeat = "    for n in range(3000):\n        area(n, 3)\n" if extra == "many" else ""
    tests = f"{setup}from lib.geometry import area\n\n\ndef test_area():\n{repeat}    assert area(2, 3) == 6\n"
    repo = _change(git_repo, commit=False, tests=tests)
    result = _invoke(repo, "--run-tests-here", commit=False)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert any(f["rule"] == "test-regression" and "assert 5 == 6" in f["message"] for f in report["findings"]), report["notes"]
    assert any("trace limit" in note for note in report["notes"]) == (extra == "many")
    assert any(f["id"].startswith("result:") for f in report["facts"]) == (extra == "exit")


def test_cli_modes_are_exclusive(git_repo):
    repo = _change(git_repo)
    for extra in ("--run-tests-here", "--test-python"):
        flags = [extra] if extra == "--run-tests-here" else [extra, sys.executable]
        assert _invoke(repo, "--run-tests", *flags).exit_code == 2
    assert _invoke(repo, "--test-env", "PATH").exit_code == 2
    assert _invoke(repo, "--run-tests-here", "--test-env", "HOME").exit_code == 2
    assert _invoke(repo, "--run-tests", "--test-env", "PATH").exit_code == 2
    assert _invoke(repo, "--test-image", _image(repo)).exit_code == 2


def test_action_cannot_choose_host_execution(git_repo, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    result = _invoke(_change(git_repo), "--run-tests-here")
    assert result.exit_code == 2 and "GitHub Actions" in result.output


def test_local_does_not_come_from_click_defaults(git_repo):
    repo = _change(git_repo)
    args = ["HEAD~1..HEAD", "--repo", str(repo.path), "--no-model"]
    result = CliRunner().invoke(review_command, args, default_map={"run_tests_here": True})
    assert result.exit_code == 2 and "explicitly" in result.output


def test_local_inherits_only_requested_variable_and_copies_each_revision(git_repo, monkeypatch):
    repo = _change(git_repo, commit=False)
    monkeypatch.setenv("TEST_MODE_FIXTURE", "requested")
    monkeypatch.setenv("OTHER_FIXTURE", "excluded")
    repo.write(
        "tests/test_geometry.py",
        """from lib.geometry import area
import os
from pathlib import Path


def test_area():
    assert os.environ["TEST_MODE_FIXTURE"] == "requested"
    assert "OTHER_FIXTURE" not in os.environ
    assert not Path(".git").exists()
    assert not Path("ignored-local").exists()
    assert not (Path.home() / "previous").exists()
    (Path.home() / "previous").touch()
    assert area(2, 3) == 6
""",
    )
    repo.write(".gitignore", "ignored-local\n")
    repo.write("ignored-local", "ignored")
    repo.commit("trusted fixture")
    repo.write("lib/geometry.py", "def area(w, h):\n    return w * h\n")
    repo.commit("repair")
    result = _invoke(repo, "--run-tests-here", "--test-env", "TEST_MODE_FIXTURE")
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert any("0 regression(s)" in note for note in report["notes"])
    assert any(f["id"] == "result:lib/geometry.py::area" for f in report["facts"])


def _image(repo, *, commit=True):
    return repo.git("rev-parse", "HEAD~1" if commit else "HEAD") + "@sha256:" + "a" * 64


@pytest.mark.parametrize("committed", [True, False])
def test_sandbox_consumer_uses_the_frozen_files_and_both_pytest_results(git_repo, monkeypatch, committed):
    repo = _change(
        git_repo,
        commit=committed,
        layout="src/",
        tests="""import atexit
import subprocess
import sys

import pytest
from lib.geometry import area

atexit.register(print, "done", file=sys.stderr)


@pytest.mark.parametrize("calls", [3000, 1])
def test_area(calls):
    for n in range(calls):
        area(n, 3)
    cmd = [sys.executable, "-c", "from lib.geometry import area; print(area(2, 3))"]
    result = int(subprocess.check_output(cmd, text=True, timeout=10))
    assert result == 6
""",
    )
    seen = []

    def synthetic(self, sha, script, body, command):
        # Exercise the real pytest launcher on our own fixture, replacing only Docker.
        assert command[:4] == ("/usr/bin/env", "PYTHONHASHSEED=0", "python", script)
        seen.append(sha)
        return test_runs.LocalTests().run(self.sources[sha], script, body, list(command[4:]))

    monkeypatch.setattr(sandbox, "_docker", lambda *a: "null" if "image" in a else "")
    monkeypatch.setattr(sandbox._Worker, "run", synthetic)
    result = _invoke(repo, "--run-tests", "--test-image", _image(repo, commit=committed), commit=committed)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert len(seen) == 2 and seen[0] == report["head"]["sha"] and seen[1] == report["base"]["sha"]
    assert any("trace limit" in note for note in report["notes"])
    assert any(f["id"] == "result:src/lib/geometry.py::area" and "test_area[1]" in f["fact"] for f in report["facts"])
    # The review groups findings by symbol. Each failing case has its own proof.
    [failure] = [f for f in report["findings"] if f["rule"] == "test-regression"]
    assert "assert 5 == 6" in failure["message"]
    proofs = {f["id"] for f in report["facts"] if f["proof"] and "assert 5 == 6" in f["text"]}
    assert proofs == {f"test:tests/test_geometry.py::test_area[{n}]" for n in (1, 3000)}
    assert "--run-tests-here" not in result.stderr


def test_failure_during_base_never_makes_the_head_a_new_failure(git_repo, monkeypatch):
    repo = _change(git_repo)
    seen = []

    def run(self, sha, *args):
        seen.append(sha)
        if len(seen) == 1:
            return 1, '\ncode-intel-pytest [1, {"tests/test_geometry.py::test_area":[false,"synthetic"]}, {}, [], false]'
        raise sandbox.Unavailable("fixture worker is unavailable")

    monkeypatch.setattr(sandbox, "_docker", lambda *a: "null" if "image" in a else "")
    monkeypatch.setattr(sandbox._Worker, "run", run)
    monkeypatch.setattr(test_runs.LocalTests, "run", lambda *a: pytest.fail("unexpected host execution"))
    result = _invoke(repo, "--run-tests", "--test-image", _image(repo))
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert len(seen) == 2 and any("fixture worker is unavailable" in note for note in report["notes"])
    assert not any(f["rule"] == "test-regression" for f in report["findings"])


def test_list_only_caller_cannot_mistake_unavailable_for_clean(git_repo):
    repo = _change(git_repo)
    with pytest.raises(sandbox.Unavailable, match="image"):
        test_runs.check_test_regressions(review(repo.path, "HEAD~1..HEAD"), repo.path)


def test_missing_runtime_is_a_note_in_text_and_json(git_repo, monkeypatch):
    repo = _change(git_repo)

    def unavailable(*args):
        raise FileNotFoundError

    monkeypatch.setattr(sandbox, "_docker", unavailable)
    monkeypatch.setattr(test_runs.LocalTests, "run", lambda *a: pytest.fail("unexpected host execution"))
    for fmt in ("text", "json"):
        args = [
            "HEAD~1..HEAD",
            "--repo",
            str(repo.path),
            "--format",
            fmt,
            "--no-cache",
            "--no-model",
            "--run-tests",
            "--test-image",
            _image(repo),
        ]
        result = CliRunner().invoke(review_command, args)
        assert result.exit_code == 0, result.output
        assert "TESTS DID NOT RUN" in result.stdout and "Docker" in result.stdout
        assert "--run-tests-here" not in result.stderr


def test_missing_interpreter_continues_review(git_repo):
    repo = _change(git_repo)
    result = _invoke(repo, "--run-tests-here", "--test-python", str(repo.path / "absent"))
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert any("TESTS DID NOT RUN" in note and "--test-python" in note for note in report["notes"])
    assert not any(f["rule"] == "test-regression" for f in report["findings"])


def test_skipped_base_test_is_not_called_a_new_failure():
    base = test_runs._decode(0, '\ncode-intel-pytest [0, {"test":[null,""]}, {}, [], false]', ["test"], {})
    head = test_runs._decode(1, '\ncode-intel-pytest [1, {"test":[false,"failed"]}, {}, [], false]', ["test"], {})
    assert test_runs._regressed("test", head, base) is None


def test_parameterized_case_is_compared_against_the_same_case(git_repo):
    repo = _change(git_repo, commit=False)
    repo.write(
        "tests/test_geometry.py",
        """import pytest
from lib.geometry import area


@pytest.mark.parametrize("h", [2, 3])
def test_area(h):
    assert area(2, h) == 2 * h
""",
    )
    repo.write("lib/geometry.py", "def area(w, h):\n    return w * h\n")
    repo.commit("check two rectangles")
    repo.write("lib/geometry.py", "def area(w, h):\n    return w + h\n")
    result = _invoke(repo, "--run-tests-here", commit=False)
    assert result.exit_code == 0, result.output
    failures = [f for f in json.loads(result.stdout)["findings"] if f["rule"] == "test-regression"]
    assert len(failures) == 1 and failures[0]["tests"] == ["tests/test_geometry.py::test_area[3]"]
    assert failures[0]["severity"] == "error"


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "[]",
        "[0, {}, {}, [], false]",
        '[0, {"test":[true,""]}, {}, [[1]], false]',
        '[0, {"test":[true,""]}, {}, [["test","unknown",{}, "k","v"]], false]',
        '[0, {"test":[true,""]}, {}, [], 0]',
        '[0, {"test":[true,""]}, {}, [], false] extra',
    ],
)
def test_incomplete_worker_output_never_produces_evidence(answer):
    with pytest.raises(sandbox.Unavailable):
        test_runs._decode(0, "\ncode-intel-pytest " + answer, ["test"], {})


def test_selected_tests_in_local_linux_image(git_repo, monkeypatch):
    image = os.environ.get("CI_PROBE_PYTEST")
    if not image:
        pytest.skip("provide CI_PROBE_PYTEST with the trusted local Python + pytest image ID")
    repo = _change(git_repo, commit=False, bundle_pytest=os.environ.get("CI_PROBE_BUNDLE_PYTEST") == "1")
    monkeypatch.setenv("CI_TEST_PARENT_MARKER", "fixture")
    repo.write(
        "tests/test_geometry.py",
        """from lib.geometry import area
import os
from pathlib import Path


def test_area():
    assert Path.home() == Path("/tmp/home")
    assert "CI_TEST_PARENT_MARKER" not in os.environ
    assert not Path(".git").exists()
    Path("only-in-container").touch()
    assert area(2, 3) == 6
""",
    )
    result = _invoke(repo, "--run-tests", "--test-image", repo.git("rev-parse", "HEAD") + "@" + image, commit=False)
    assert result.exit_code == 0, result.exception
    assert not (repo.path / "only-in-container").exists()
    report = json.loads(result.stdout)
    assert any(f["rule"] == "test-regression" and "assert 5 == 6" in f["message"] for f in report["findings"]), report["notes"]
    assert any(f["id"] == "result:lib/geometry.py::area" for f in report["facts"])

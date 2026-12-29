"""The owner timing snapshot comes from complete, pinned Actions attempts."""

import importlib
import io
import json
import zipfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
REPO = "owner/code-intel"
BASE = f"/repos/{REPO}"
CHECKOUT = "a" * 40
HEAD = "b" * 40
FILES = [f"code_intel/tests/test_{index}.py" for index in range(10)]


def _archive(name, report):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr(f"{name}.json", json.dumps(report))
    return raw.getvalue()


@pytest.fixture
def refresh(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    module = importlib.import_module("refresh_test_weights")
    for name in [*FILES[1:], "code_intel/tests/test_new.py"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# test\n")
    output = tmp_path / module.OWNER_TIMINGS
    output.parent.mkdir(parents=True)
    output.write_text(json.dumps({FILES[1]: 7}))
    return module, tmp_path, output


def _github(*, conclusion="success", partial=False, wrong_artifact=False, omit_source_file=False):
    route = f"{BASE}/actions/runs/10/attempts/2"
    names = [f"tests (Python 3.11, part {part} of 10)" for part in range(1, 11)]
    names += ["pytest (ubuntu-latest, Python 3.11)"]
    jobs = [
        {"id": index, "name": name, "run_id": 10, "run_attempt": 2, "conclusion": "success", "status": "completed"}
        for index, name in enumerate(names, 1)
        if not (partial and index == 1)
    ]
    run = {
        "id": 10,
        "run_attempt": 2,
        "status": "completed",
        "conclusion": conclusion,
        "path": ".github/workflows/test.yml",
        "event": "pull_request",
        "head_sha": HEAD,
    }
    requests = {
        route: run,
        f"{route}/jobs?per_page=100": {"total_count": len(jobs), "jobs": jobs},
        f"{BASE}/git/commits/{CHECKOUT}": {"tree": {"sha": "c" * 40}},
        f"{BASE}/git/trees/{'c' * 40}?recursive=1": {
            "truncated": False,
            "tree": [{"path": path, "type": "blob"} for path in FILES if not (omit_source_file and path == FILES[0])],
        },
    }
    checkout_log = (f"2026-01-01T00:00:00Z [command]/usr/bin/git log -1 --format=%H\n2026-01-01T00:00:00Z '{CHECKOUT}'\n").encode()
    requests.update({f"{BASE}/actions/jobs/{job['id']}/logs": checkout_log for job in jobs})
    artifacts = []
    for part, path in enumerate(FILES, 1):
        stem = f"part-3.11-{part}-2"
        artifacts.append(
            {
                "id": part,
                "name": stem if not (wrong_artifact and part == 1) else "part-3.11-1-1",
                "expired": False,
                "workflow_run": {"id": 10},
            }
        )
        requests[f"{BASE}/actions/artifacts/{part}/zip"] = _archive(stem, {"given": [path], "files": {path: float(part)}, "plan": "d" * 64})
    requests[f"{BASE}/actions/runs/10/artifacts?per_page=100"] = {"total_count": len(artifacts), "artifacts": artifacts}

    def get(path):
        reply = requests[path]
        return reply if isinstance(reply, bytes) else json.dumps(reply).encode()

    return get


def test_refresh_pins_attempt_and_tested_checkout_and_repeats_exactly(refresh):
    module, root, output = refresh
    module.refresh(root, REPO, [(10, 2)], _github())
    first = output.read_bytes()
    module.refresh(root, REPO, [(10, 2)], _github())
    assert output.read_bytes() == first
    snapshot = json.loads(first)
    assert snapshot["sources"] == [{"run": 10, "attempt": 2, "checkout": CHECKOUT}]
    assert snapshot["centiseconds"] == {name: index * 100 for index, name in enumerate(FILES, 1) if index != 1}
    from test_parts import _owner_assignment

    shards, _ = _owner_assignment(root, 10)
    assert sorted(name for shard in shards for name in shard) == [*FILES[1:], "code_intel/tests/test_new.py"]


@pytest.mark.parametrize(
    "bad_input",
    [
        {"conclusion": "failure"},
        {"partial": True},
        {"wrong_artifact": True},
        {"omit_source_file": True},
    ],
)
def test_refresh_refuses_invalid_attempt_without_replacing_snapshot(refresh, bad_input):
    module, root, output = refresh
    old = output.read_bytes()
    with pytest.raises(ValueError):
        module.refresh(root, REPO, [(10, 2)], _github(**bad_input))
    assert output.read_bytes() == old


def test_refresh_keeps_the_previous_snapshot_if_the_write_fails(refresh, monkeypatch):
    module, root, output = refresh
    old = output.read_bytes()
    before = set(output.parent.iterdir())

    def interrupted_write(path, text, **kwargs):
        with path.open("w", **kwargs) as stream:
            stream.write(text[:15])
        raise OSError("simulated interrupted write")

    monkeypatch.setattr(Path, "write_text", interrupted_write)
    with pytest.raises(OSError, match="interrupted write"):
        module.refresh(root, REPO, [(10, 2)], _github())
    assert output.read_bytes() == old
    assert set(output.parent.iterdir()) == before

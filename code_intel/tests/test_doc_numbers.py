"""eval/doc_numbers.py: a project of another language is built, judged by its compiler's answers, and shown on the page."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.measuring

ROOT = Path(__file__).resolve().parents[2]
SHOP = """\
package shop

func price() int { return 1 }

func Total() int { return price() }
"""
SHOP_TEST = """\
package shop

import "testing"

func TestTotal(t *testing.T) { Total() }
"""


def _call(file: str, line: int, name: str, *targets: list) -> str:
    row = {"file": file, "line": line, "col": 27, "name": name, "shape": "f()", "targets": list(targets)}
    return json.dumps(row if targets else {**row, "why": "outside"}) + "\n"


def test_the_page_shows_a_go_project_beside_the_python_ones(tmp_path: Path) -> None:
    repo = tmp_path / "shop"
    repo.mkdir()
    other = "package shop\n\nfunc Tax() int { return price() }\n"  # for another system: this build's answers say nothing of it
    for name, text in {"go.mod": "module shop\n\ngo 1.22\n", "shop.go": SHOP, "shop_test.go": SHOP_TEST, "shop_windows.go": other}.items():
        (repo / name).write_text(text)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    answers = tmp_path / "shop.jsonl"
    # the third line is a call that the compiler sees and the source does not have: the page has to show a missing link, too
    answers.write_text(
        _call("shop.go", 5, "price", ["shop.go", 3, "price"])
        + _call("shop_test.go", 5, "Total", ["shop.go", 5, "Total"])
        + _call("shop.go", 3, "Total", ["shop.go", 5, "Total"])
        + _call("shop.go", 5, "Println")
    )
    command = [sys.executable, "eval/doc_numbers.py", "--calls", f"shop={repo}={answers}", "--work", str(tmp_path / "work"), "--json"]
    run = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr
    saved = json.loads(run.stdout)
    assert saved["calls"][0]["judged"] == {
        "code": {"linked": 1, "possible": 0, "MISSING": 1},
        "tests": {"linked": 1, "possible": 0, "MISSING": 0},
    }

    sys.path.insert(0, str(ROOT))
    from eval.doc_numbers import _right, render_benchmarks

    page = render_benchmarks([], saved["meta"], saved["calls"])
    again = page.split("```bash\n")[1].split("```")[0]  # who runs the command at the top gets this project's row, too
    assert "--calls shop=<checkout>=<shop.jsonl>" in again
    assert "| shop | Go | 1 of 2 (50.0%) | 1 of 1 (100.0%) | 0 | 1 | 3 | 0 | 1 |" in page  # Tax's link has no answer
    assert "go run . <shop>" in page
    assert _right({"linked": 4999, "possible": 0, "MISSING": 1}) == "4,999 of 5,000 (99.9%)"  # one is missing: not all


def _commit(repo: Path, file: str) -> str:
    (repo / file).parent.mkdir(parents=True, exist_ok=True)
    (repo / file).write_text(file)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", file], check=True)
    return subprocess.run([*git, "rev-parse", "--short=9", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


def test_the_page_names_a_commit_that_its_reader_can_check_out(tmp_path: Path) -> None:
    sys.path.insert(0, str(ROOT))
    from eval.doc_numbers import measured_commit

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    public = _commit(tmp_path, "code_intel/cli.py")
    assert measured_commit(tmp_path) == {"sha": public, "beside": "a commit of this checkout alone, as far as git knows here"}
    subprocess.run(["git", "-C", str(tmp_path), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    assert measured_commit(tmp_path) == {"sha": public, "beside": ""}
    _commit(tmp_path, "eval/judge.py")
    _commit(tmp_path, "code_intel/tests/test_judge.py")
    assert measured_commit(tmp_path) == {"sha": public, "beside": "with the measuring scripts that came with this page"}
    _commit(tmp_path, "pipeline/scan.py")
    assert measured_commit(tmp_path) == {"sha": public, "beside": "with changes that are not public yet"}


def test_the_verdicts_of_a_python_project_add_up_on_the_page() -> None:
    sys.path.insert(0, str(ROOT))
    from eval.doc_numbers import render_benchmarks

    graded = {"edges": 1100, "agree": 1000, "override": 40, "disagree": 10, "unknown": 50, "precision": 0.9901}
    shop = {
        "subject": "shop",
        "sha": "abc",
        "build_s": 1.5,
        "nodes": 10,
        "edges": 20,
        "calls": graded,
        "docs_pages": 1,
        "docs_s": 0.1,
        "docs_facts": {},
    }
    commands = {
        "build": "code-intel build",
        "calls": "python eval/jedi_calls.py",
        "docs": "code-intel docs",
        "docs_facts": "python eval/docs_facts.py",
    }
    beside = {"beside": "with the measuring scripts that came with this page"}
    page = render_benchmarks([{**shop, **beside, "commands": commands}], {"code_intel": "abc", "machine": "Linux, 2 cores", **beside})
    assert "Measured at code-intel `abc` (with the measuring scripts that came with this page) on public repos" in page
    assert "| shop | `abc` (with the measuring scripts that came with this page) |" in page
    assert "| shop | 1,100 | 1,000 | 40 | 10 | 50 | 0.990 |" in page
    nearly = {"edges": 36388, "agree": 36383, "override": 0, "disagree": 5, "unknown": 0, "precision": 0.9999}
    page = render_benchmarks([{**shop, "calls": nearly, "commands": commands}], {"code_intel": "abc", "machine": "Linux, 2 cores"})
    assert "| shop | 36,388 | 36,383 | 0 | 5 | 0 | 0.999 |" in page  # five are wrong: 1.000 would say that none is
    assert "The middle of 3 builds on Linux, 2 cores" in page


def test_the_readme_says_how_many_of_the_symbols_once_called_dead_still_are() -> None:
    sys.path.insert(0, str(ROOT))
    from eval.doc_numbers import render_readme_table

    def row(still: int, right: float | None) -> str:
        shop = {"subject": "shop", "build_s": 1.5, "nodes": 10, "edges": 20}
        dead = {"dead": {"labelled": 40, "still_dead": still, "precision_on_still_dead": right}}
        table = render_readme_table([{**shop, "labels": dead}], {"code_intel": "abc"})
        return next(line for line in table.splitlines() if "called dead" in line)

    label = "| Symbols that an older build called dead: how many this one does | "
    assert row(0, None) == label + "none of 40 |"
    assert row(1, 1.0) == label + "1 of 40, and it is dead |"
    assert row(4, 0.75) == label + "4 of 40, 3 of them dead |"

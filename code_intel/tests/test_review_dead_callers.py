"""The review reports who calls unreachable code, through the real command."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.commands import cli

CASES = {
    "python": (
        "main.py",
        {},
        "def _dead_root():\n    return 1\n\nif __name__ == '__main__':\n    print(3)\n",
        "def _dead_root():\n    return _called()\n\ndef _called():\n    return 1\n\n"
        "def _orphan():\n    return 2\n\ndef _live():\n    return 3\n\nif __name__ == '__main__':\n    print(_live())\n",
        "_dead_root",
        2,
    ),
    "typescript": (
        "main.ts",
        {"package.json": '{"name":"sample","private":true,"scripts":{"start":"node main.js"}}\n'},
        "function _deadRoot() { return 1; }\nconsole.log(3);\n",
        "function _deadRoot() { return _called(); }\nfunction _called() { return 1; }\n"
        "function _orphan() { return 2; }\nfunction _live() { return 3; }\nconsole.log(_live());\n",
        "_deadRoot",
        1,
    ),
    "go": (
        "main.go",
        {"go.mod": "module example.invalid/sample\n\ngo 1.23\n"},
        "package main\n\nfunc deadRoot() int { return 1 }\n\nfunc main() { println(3) }\n",
        "package main\n\nfunc deadRoot() int { return _called() }\nfunc _called() int { return 1 }\n"
        "func _orphan() int { return 2 }\nfunc _live() int { return 3 }\n\nfunc main() { println(_live()) }\n",
        "deadRoot",
        3,
    ),
    "rust": (
        "src/main.rs",
        {"Cargo.toml": '[package]\nname="sample"\nversion="0.1.0"\nedition="2021"\n'},
        'fn dead_root() -> i32 { 1 }\nfn main() { println!("{}", 3); }\n',
        "fn dead_root() -> i32 { _called() }\nfn _called() -> i32 { 1 }\nfn _orphan() -> i32 { 2 }\n"
        'fn _live() -> i32 { 3 }\nfn main() { let value = _live(); println!("{}", value); }\n',
        "dead_root",
        1,
    ),
}


@pytest.mark.parametrize("language", CASES)
def test_review_cites_the_unreachable_caller(git_repo, monkeypatch, language):
    path, files, before, after, caller, line = CASES[language]
    repo = git_repo(language)
    for name, text in files.items():
        repo.write(name, text)
    repo.write(path, before)
    repo.commit("base")
    repo.write(path, after)
    repo.commit("extract helpers")
    monkeypatch.chdir(repo.path)
    result = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--no-model", "--format", "json"])
    assert result.exit_code == 0, result.output
    findings = {f["symbol"].rsplit(":", 2)[1]: f for f in json.loads(result.output)["findings"] if f["rule"] == "new-dead-code"}
    assert "_live" not in findings
    orphan = findings["_orphan"]
    assert orphan["facts"]["callers"] == 0 and orphan["evidence"] == []
    called = findings["_called"]
    assert "has callers but none are reachable" in called["title"]
    assert called["facts"]["callers"] == 1
    assert called["facts"]["dead_status"] == "dead"
    [site] = called["evidence"]
    assert (site["path"], site["line"], site["side"]) == (path, line, "RIGHT")
    assert caller in site["note"] and "_called()" in site["snippet"] and site["in_diff"]


def test_a_caller_that_remains_is_cited_before_the_former_caller(git_repo, monkeypatch):
    repo = git_repo("lost-reachability")
    before = """def _helper():
    return 1

def _bridge():
    return _helper()

def main():
    return _helper()

if __name__ == "__main__":
    main()
"""
    repo.write("main.py", before)
    repo.commit("two callers")
    repo.write("main.py", before.replace("def main():\n    return _helper()", "def main():\n    return 0"))
    repo.commit("remove the reachable call")
    monkeypatch.chdir(repo.path)
    result = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--no-model", "--format", "json"])
    assert result.exit_code == 0, result.output
    [finding] = [
        f for f in json.loads(result.output)["findings"] if f["rule"] == "new-dead-code" and f["symbol"] == "main.py:_helper:Function"
    ]
    assert "still has callers but none are reachable" in finding["title"]
    assert finding["facts"]["callers"] == 1
    assert [(e["side"], e["line"]) for e in finding["evidence"]] == [("RIGHT", 5), ("LEFT", 8)]

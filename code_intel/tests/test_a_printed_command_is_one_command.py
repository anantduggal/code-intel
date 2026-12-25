"""A test command that we print does what it says when somebody pastes it: one program for each command, which gets the names of the tests and nothing
else, whatever is in a name. All lines go to the shell at once, as from a copied block. A plain zsh, which a Mac starts with, takes ``#`` for a word,
and a bash that somebody types in takes ``!!`` for the command before."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.advanced.resolve import NodeInfo
from code_intel.advanced.tests_for import SelectedTest, run_commands

PROGRAMS = ("npx", "node", "npm", "pytest", "go", "cargo")
STAND_IN = """#!{python} -I
import json, os, sys
with open({log!r}, "a") as log:
    log.write(json.dumps([os.path.basename(sys.argv[0]), os.path.relpath(os.getcwd(), {root!r}), sys.argv[1:]]) + "\\n")
"""
NAMES = ("plain", "it's a", "a\nb; touch PWNED #", "c\rtouch PWNED", "d\x03touch PWNED", "it's\n!!", "=ls", "a\u202eb")


def _hit(path: str, name: str = "", kind: str = "File") -> SelectedTest:
    return SelectedTest(NodeInfo(f"{path}:{name}:{kind}", name or path, kind, path, 1, 2, True), 1.0, "calls")


@pytest.mark.parametrize(
    "shell",
    [["zsh", "-f", "-i"], ["bash", "--norc", "--noprofile", "-i"], ["bash"], ["sh"]],
    ids=["zsh", "bash", "bash that reads a file", "sh"],
)
def test_a_shell_starts_what_is_printed_and_nothing_else(tmp_path: Path, shell: list[str]) -> None:
    if shutil.which(shell[0]) is None:
        pytest.skip(f"{shell[0]} is not installed")
    root, programs, log = tmp_path / "repo", tmp_path / "bin", tmp_path / "log"
    files, hits, wanted = {}, [], []
    for name in NAMES:
        files |= {
            f"web/{name}.test.ts": "",
            f"own/{name}/package.json": json.dumps({"scripts": {"test": "make all"}}),
            f"own/{name}/{name}.test.mjs": "import 'node:test'",
        }
        files |= {f"go/{name}/go.mod": "", f"go/{name}/{name}/x_test.go": "", f"rs/{name}/Cargo.toml": "", f"rs/{name}/tests/{name}.rs": ""}
        hits += [
            _hit(f"web/{name}.test.ts"),
            _hit(f"own/{name}/{name}.test.mjs"),
            _hit(f"py/{name}/test_a.py", "test_a", "Function"),
        ]
        hits += [_hit(f"go/{name}/{name}/x_test.go", "TestA", "Function"), _hit(f"rs/{name}/tests/{name}.rs", "adds", "Function")]
        wanted += [
            ["node", f"own/{name}", ["--test", f"{name}.test.mjs"]],
            ["go", f"go/{name}", ["test", f"./{name}", "-run", "^(TestA)$"]],
            ["cargo", ".", ["test", "--manifest-path", f"rs/{name}/Cargo.toml", "--test", name, "--", "adds"]],
        ]
    wanted.append(["npx", ".", ["vitest", "run", *(f"web/{name}.test.ts" for name in NAMES)]])
    wanted.append(["pytest", ".", [hit.node_id for hit in hits if hit.node.file_path.startswith("py/")]])
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    programs.mkdir()
    for program in PROGRAMS:
        (programs / program).write_text(STAND_IN.format(python=sys.executable, log=str(log), root=str(root)))
        (programs / program).chmod(0o755)
    commands = run_commands(hits, roots={"": root})
    pasted = "".join(f"{command}\n" for command in commands)
    env = {**os.environ, "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}"}
    subprocess.run(shell, input=pasted.encode(), cwd=root, env=env, capture_output=True, timeout=60, check=False)
    started = [json.loads(line) for line in log.read_text().splitlines()]
    assert not [path for path in root.rglob("*") if path.name == "PWNED"]
    if shell != ["sh"]:  # the one of Debian does not know how such a name is written: it starts nothing of it, and has another name
        assert sorted(started) == sorted(wanted)
    assert len(started) <= len(commands) and all(command.isprintable() for command in commands)

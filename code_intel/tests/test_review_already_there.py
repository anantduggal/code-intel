"""The real review reports repeated code as a suggestion without needing a model."""

from __future__ import annotations

import json
import textwrap

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.pr.markdown import GITHUB_LIMIT
from code_intel.review import one_reader
from code_intel.review.already_there import Candidate, Place
from code_intel.review.issues import Answer
from code_intel.review.model import Report
from code_intel.review.price import Reply, Use
from code_intel.review.render import render_answer_markdown
from code_intel.tests.test_review_around import _plays_codex, _review

BODY = """\
    record = raw.strip()
    pieces = record.split(":", maxsplit=2)
    if len(pieces) != 3:
        return None
    number = pieces[1].replace("_", "")
    if not number.isdecimal():
        return None
    label = pieces[0].strip().lower()
    flags = [flag.strip() for flag in pieces[2].split(",")]
    if not label:
        return None
"""
RECORD = '    return {"label": label, "number": int(number), "flags": flags}\n'
BLOCK = """\
    result = []
    for flag in flags:
        if flag.startswith("+"):
            result.append(flag.removeprefix("+").upper())
        elif flag.endswith("?"):
            result.extend(flag.split("/"))
    result.sort(key=str.casefold)
    return tuple((label, entry) for entry in result)
"""


@pytest.fixture(autouse=True)
def _no_graph_in_the_question() -> None:
    """Use the real graph subprocess when a test plays Codex."""


def _run(repo, fmt):
    result = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-model", "--format", fmt])
    assert result.exit_code == 0, result.output + str(result.exception)
    return result.stdout


@pytest.mark.parametrize(("ending", "kind"), [(RECORD, "whole"), (BLOCK, "block")], ids=["whole", "block"])
def test_review_shows_both_functions_as_a_suggestion(git_repo, ending, kind):
    repo = git_repo("copied-records")
    repo.write("existing.py", "def read_record(raw):\n" + BODY + RECORD)
    repo.commit("read records")
    repo.write(
        "copied.py",
        "def read_again(raw):\n" + BODY + ending + '\nif __name__ == "__main__":\n    import sys\n\n    print(read_again(sys.argv[1]))\n',
    )
    repo.commit("read another record")

    data = json.loads(_run(repo, "json"))
    assert data["issues"] == []
    [pair] = data["repeated_code"]
    assert pair["kind"] == kind
    assert (pair["changed"]["path"], pair["changed"]["function"], pair["changed"]["first"]) == ("copied.py", "read_again", 2)
    assert (pair["existing"]["path"], pair["existing"]["function"], pair["existing"]["first"]) == ("existing.py", "read_record", 2)
    assert pair["suggestion"].startswith("Consider ")
    assert "SUGGESTED CODE REUSE" in _run(repo, "text")
    for bad in ("warning", "low"):  # a suggestion closes no gate
        args = ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-model", "--fail-on", bad]
        assert CliRunner().invoke(cli, args).exit_code == 0
    comment = _run(repo, "markdown")
    assert "Suggested code reuse" in comment
    assert "def read_again(raw):" in comment and "def read_record(raw):" in comment


@pytest.mark.parametrize(
    ("path", "call", "keep"),
    [
        ("{}.py", "    key = pieces[0].strip().lower()\n    return handlers[key](label, record)\n", "def {}(raw, handlers):\n"),
        ("{}.py", "    return handlers[pick(label)](record)\n", "def {}(raw, handlers):\n"),
        ("{}.py", "    return handlers.byname[label].start(record)\n", "def {}(raw, handlers):\n"),
        ("{}.py", "    return (lambda record: record)(label)\n", "def {}(raw, handlers):\n"),
        ("{}.py", "    return (pick)(label)\n", "def {}(raw, handlers):\n"),
    ],
    ids=["by a name", "by what a call gives", "a method of what stands there", "a function without a name", "a name in brackets"],
)
def test_review_names_no_index_as_a_function_that_is_called(git_repo, path, call, keep):
    """``handlers[key](..)`` runs some function, and it is not ``key``."""
    repo = git_repo("handlers")
    repo.write(path.format("existing"), keep.format("read_record") + BODY + call)
    repo.commit("read records")
    repo.write(path.format("copied"), keep.format("read_again") + BODY + call)
    repo.commit("read them again")
    [pair] = json.loads(_run(repo, "json"))["repeated_code"]
    assert {"key", "label", "handlers", "record"}.isdisjoint(pair["calls"]) and {"strip", "split"} <= set(pair["calls"]), pair["calls"]
    assert ("pick" in pair["calls"], "start" in pair["calls"]) == ("pick" in call, "start" in call)


def test_review_with_no_repeat_does_not_print_a_suggestion(git_repo):
    repo = git_repo("no-repeated-code")
    repo.write("existing.py", "def read_record(raw):\n" + BODY + RECORD)
    repo.commit("read records")
    repo.write("new.py", "def source_label():\n    return 'queue'\n")
    repo.commit("name a source")
    assert "repeated_code" not in json.loads(_run(repo, "json"))


def test_review_comment_has_room_for_both_places_of_five_long_suggestions():
    answer = Answer()
    body = "    output.append(format_record(entry))\n" * 3000
    for n in range(5):
        changed = Place(f"new{n}.py", f"changed_{n}", 1, 3000, 1, 3000, body)
        existing = Place(f"existing{n}.py", f"existing_{n}", 1, 3000, 1, 3000, body)
        answer.repeated_code.append(Candidate("whole", changed, existing))
    comment = render_answer_markdown(Report("a", "b", "a" * 40, "b" * 40), answer)
    assert len(comment) <= GITHUB_LIMIT
    assert all(pair.changed.title() in comment and pair.existing.title() in comment for pair in answer.repeated_code)
    assert "<!-- code-intel-review:" in comment


def test_review_recognizes_typescript_components_as_functions(git_repo):
    repo = git_repo("copied-components")
    body = """
  const fields = raw.trim().split(":");
  const code = fields[0].toLowerCase();
  const label = fields.slice(1).join(" ");
  if (!code.startsWith("record-")) {
    return <p>Missing record</p>;
  }
  return <section data-record={code}><strong>{label}</strong></section>;
};
"""
    repo.write("Existing.tsx", "export const RecordView = ({raw}: {raw: string}) => {" + body)
    repo.commit("record view")
    repo.write("Copied.tsx", "export const DuplicateView = ({raw}: {raw: string}) => {" + body)
    repo.commit("copy record rendering")
    [pair] = json.loads(_run(repo, "json"))["repeated_code"]
    assert pair["changed"]["path"] == "Copied.tsx"
    assert pair["existing"]["path"] == "Existing.tsx"


@pytest.mark.parametrize(
    ("before", "after", "suggests"),
    [
        ('import { it } from "vitest";\nit', 'import { describe as suite } from "vitest";\nsuite', False),
        ("it", "describe", False),
        (
            "function it(label: string, run: () => string) { return run(); }\nit",
            "function it(label: string, run: () => string) { return run(); }\nit",
            True,
        ),
        ('import { it } from "vitest";\nit', "", True),
    ],
    ids=["imported-runner", "global-runner", "project-binding", "test-beside-code"],
)
def test_review_skips_reuse_only_between_two_test_callbacks(git_repo, before, after, suggests):
    repo = git_repo("callback-reuse")
    body = """\
  const fields = readEnteredRecord().trim().split(":");
  const code = fields[0].toLowerCase();
  const label = fields.slice(1).join(" ");
  if (!code.startsWith("record-")) {
    return missingRecordLabel(code);
  }
  return formatRecordLabel(code, label);
"""

    def source(registration, title):
        if registration:
            return registration + f'("{title}", () => {{\n' + body + "});\n"
        return "export function produce() {\n" + body + "}\n"

    repo.write("alpha/test.ts", source(before, "existing record"))
    repo.commit("read a record")
    repo.write("beta/test.ts", source(after, "another record"))
    repo.commit("read another record")
    repeated = json.loads(_run(repo, "json")).get("repeated_code", [])
    assert bool(repeated) == suggests
    if suggests:
        assert repeated[0]["existing"]["path"] == "alpha/test.ts"
        assert repeated[0]["changed"]["path"] == "beta/test.ts"


@pytest.mark.parametrize("kind", ["moved", "generated", "tests", "vendored"])
def test_review_skips_repeats_outside_source_work(git_repo, kind):
    repo = git_repo("repeat-scope")
    existing = "test_existing.py" if kind == "tests" else "existing.py"
    repo.write(existing, "def read_record(raw):\n" + BODY + RECORD)
    if kind == "moved":
        repo.write("old.py", "def read_again(raw):\n" + BODY + RECORD)
    repo.commit("read records")
    if kind == "moved":
        repo.git("mv", "old.py", "new.py")
    else:
        new = "test_copied.py" if kind == "tests" else "copied.py"
        if kind == "vendored":
            new = "third_party/copied.py"
        marker = "# Automatically generated. Do not edit.\n" if kind == "generated" else ""
        repo.write(new, marker + "def read_again(raw):\n" + BODY + RECORD)
    repo.commit(kind)
    assert "repeated_code" not in json.loads(_run(repo, "json"))


def test_review_skips_two_overrides_of_the_same_python_base_method(git_repo):
    repo = git_repo("base-methods")
    repo.write("reader.py", "class Reader:\n    def read(self, raw):\n        raise NotImplementedError\n")

    def implementation(name):
        return f"from reader import Reader\n\nclass {name}(Reader):\n    def read(self, raw):\n" + textwrap.indent(BODY + RECORD, "    ")

    repo.write("first.py", implementation("First"))
    repo.commit("one reader implementation")
    repo.write("second.py", implementation("Second"))
    repo.commit("another reader implementation")
    assert "repeated_code" not in json.loads(_run(repo, "json"))


def test_review_keeps_graph_findings_if_reuse_search_has_a_fault(git_repo, monkeypatch):
    repo = git_repo("reuse-search-error")
    repo.write("existing.py", "def earlier():\n    return 1\n")
    repo.commit("an earlier function")
    repo.write("new.py", "def unused():\n    return 42\n")
    repo.commit("add a function nobody calls")
    expected = json.loads(_run(repo, "json"))["issues"]
    assert expected

    def fail(_context):
        raise RuntimeError("reuse search fixture")

    monkeypatch.setattr("code_intel.review.already_there.candidates", fail)
    showed = json.loads(_run(repo, "json"))
    assert showed["issues"] == expected
    assert "repeated_code" not in showed

    answer = Reply(
        '{"issues": [{"path": "new.py", "line": 2, "what": "The returned constant is wrong for this fixture."}]}',
        Use("gpt-6.2-sol", input=1_000_000),
    )
    monkeypatch.setattr(one_reader, "_without_a_shell", lambda *_a, **_k: answer)
    monkeypatch.setattr(one_reader, "candidates", fail)
    found = one_reader.review(repo.path, "HEAD~1", "HEAD", "gpt-6.2-sol")
    assert [issue.what for issue in found.issues] == ["The returned constant is wrong for this fixture."]
    assert found.repeated_code == []


def test_review_skips_two_implementations_of_the_same_interface_method(git_repo):
    repo = git_repo("interface-methods")
    repo.write("go.mod", "module example.com/records\n\ngo 1.22\n")
    body = """{
        value := strings.TrimSpace(raw)
        parts := strings.SplitN(value, ":", 3)
        if len(parts) < 3 {
            return ""
        }
        label := strings.ToLower(parts[0])
        data := strings.TrimSuffix(parts[1], ".")
        return label + ":" + strings.ReplaceAll(data, " ", "_") + ":" + parts[2]
    }
"""
    repo.write(
        "first.go",
        'package records\n\nimport "strings"\n\ntype Reader interface { Read(raw string) string }\n'
        "type First struct {}\nvar _ Reader = First{}\nfunc (First) Read(raw string) string " + body,
    )
    repo.commit("one implementation")
    repo.write(
        "second.go",
        'package records\n\nimport "strings"\n\ntype Second struct {}\n'
        "var _ Reader = Second{}\nfunc (Second) Read(raw string) string " + body,
    )
    repo.commit("another implementation")
    assert "repeated_code" not in json.loads(_run(repo, "json"))


def test_review_keeps_suggestions_when_the_model_has_no_graph_budget(git_repo, monkeypatch, tmp_path):
    repo = git_repo("copied-records")
    repo.write("existing.py", "def read_record(raw):\n" + BODY + RECORD)
    repo.commit("read records")
    repo.write("copied.py", "def read_again(raw):\n" + BODY + RECORD)
    repo.commit("read another record")
    _plays_codex(
        r"""
import json
import sys

if sys.argv[1:3] == ["features", "list"]:
    print("shell_tool stable false\nview_image stable false")
    sys.exit()
if sys.argv[1:3] == ["debug", "models"]:
    print('{"models": [{"slug": "gpt-6.2-sol"}]}')
    sys.exit()
prompt = sys.stdin.read()
assert "read_again" in prompt and "read_record" not in prompt
with open(sys.argv[sys.argv.index("-o") + 1], "w") as output:
    json.dump({"issues": []}, output)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1_000_000, "cached_input_tokens": 0, "output_tokens": 20}}))
""",
        monkeypatch,
        tmp_path,
    )
    data = json.loads(_review(repo, "--format", "json").stdout)
    assert len(data["stats"]["model_calls"]) == 1
    [pair] = data["repeated_code"]
    assert (pair["changed"]["path"], pair["existing"]["path"]) == ("copied.py", "existing.py")

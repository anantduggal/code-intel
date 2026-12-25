"""Specs: a change that edits a string naming a symbol, or a generated file's inputs, points at the code it affects."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import pytest

from code_intel.review import generated, listed, text_links
from code_intel.review.engine import review


@dataclass
class View:
    """A change as the detectors read it: files at base and head, and the lines it adds and deletes."""

    head: dict[str, str]
    base: dict[str, str] = field(default_factory=dict)
    added: dict[str, set[int]] = field(default_factory=dict)
    removed: dict[str, set[int]] = field(default_factory=dict)

    def read(self, side: str, path: str) -> str | None:
        return (self.head if side == "head" else self.base or self.head).get(path)

    def exists(self, path: str) -> bool:
        return path in self.head

    def uses(self, word: str) -> list[tuple[str, int]]:
        pattern = re.compile(rf"\b{re.escape(word)}\b")
        return [
            (path, n)
            for path, text in sorted(self.head.items())
            if path.endswith(".py")
            for n, line in enumerate(text.splitlines(), start=1)
            if pattern.search(line)
        ]


SCORES = "def score(a, b):\n    '''Score two labelings.\n\n    Examples\n    --------\n    '''\n    return 0\n"
CHECK = (
    "IGNORED = [\n"  # 1
    '    "pkg.metrics.scores.score",\n'  # 2
    '    "pkg.metrics.scores.other",\n'  # 3
    "]\n"  # 4
    "\n"  # 5
    "def test_docstring(name):\n"  # 6
    "    if name in IGNORED:\n"  # 7
    "        return\n"  # 8
)
HEAD = {
    "pkg/__init__.py": "",
    "pkg/metrics/__init__.py": "",
    "pkg/metrics/scores.py": SCORES + "def other():\n    return 1\n",
}


def test_removing_a_symbol_from_an_ignore_list_points_at_the_symbol_and_at_the_check_that_reads_the_list():
    after = CHECK.replace('    "pkg.metrics.scores.score",\n', "")
    view = View(head={**HEAD, "tests/test_docs.py": after}, base={**HEAD, "tests/test_docs.py": CHECK})
    view.removed = {"tests/test_docs.py": {2}}

    [pointer] = listed.pointers(view)

    assert (pointer.rule, pointer.path, pointer.line, pointer.side) == ("listed-symbol", "tests/test_docs.py", 2, "base")
    assert "removes `pkg.metrics.scores.score` from `IGNORED`" in pointer.title
    assert listed.Site("pkg/metrics/scores.py", 1, 7, "what `pkg.metrics.scores.score` names") in pointer.sites
    assert ("tests/test_docs.py", 6) in [(s.path, s.start) for s in pointer.sites if "reads" in s.note]


def test_an_added_entry_point_and_test_id_resolve_to_the_symbols_they_name():
    registry = 'HANDLERS = {"score": "pkg.metrics.scores:score", "t": "pkg/metrics/scores.py::other"}\n'
    view = View(head={**HEAD, "pkg/plugins.py": registry}, added={"pkg/plugins.py": {1}})

    named = {(s.path, s.start) for p in listed.pointers(view) for s in p.sites if "names" in s.note}

    assert named == {("pkg/metrics/scores.py", 1), ("pkg/metrics/scores.py", 8)}


def test_strings_that_name_nothing_here_or_only_move_or_sit_outside_a_collection_point_at_nothing():
    before = 'SKIP = ["outside.lib.thing", "pkg.metrics.scores.score"]\nrun("pkg.metrics.scores.other")\n'
    after = 'SKIP = [\n    "pkg.metrics.scores.score",\n    "outside.lib.thing2",\n]\nrun("pkg.metrics.scores.score")\n'
    view = View(head={**HEAD, "pkg/cfg.py": after}, base={**HEAD, "pkg/cfg.py": before})
    view.removed, view.added = {"pkg/cfg.py": {1, 2}}, {"pkg/cfg.py": {1, 2, 3, 4, 5}}

    assert listed.pointers(view) == []


FACTS = "FACTS = [\n    'a',\n    'b',\n]\n\ndef compute(facts):\n    return sorted(facts)\n"
TABLE = '"""The return value of ``pkg.facts.compute``.\n\nDo NOT manually\nedit this file.\n"""\nTABLE = ["a", "b"]\n'


def test_editing_the_input_of_a_generated_file_points_at_it_to_regenerate():
    view = View(head={**HEAD, "pkg/facts.py": FACTS, "pkg/table.py": TABLE}, added={"pkg/facts.py": {3}})

    [pointer] = generated.pointers(view, marked=["pkg/table.py"])

    assert (pointer.rule, pointer.path, pointer.line) == ("generated-input-changed", "pkg/facts.py", 3)
    assert "`pkg/table.py` is generated from `pkg/facts.py`" in pointer.title
    assert pointer.sites[0] == listed.Site("pkg/table.py", 3, 3, "generated: Do NOT manually edit", "generated")


def test_editing_a_generated_file_by_hand_says_the_edit_is_lost():
    view = View(head={**HEAD, "pkg/facts.py": FACTS, "pkg/table.py": TABLE}, added={"pkg/table.py": {6}})

    [pointer] = generated.pointers(view, marked=[])

    assert (pointer.rule, pointer.path, pointer.line) == ("generated-hand-edited", "pkg/table.py", 6)


def test_a_script_that_names_the_file_and_writes_files_is_its_generator():
    script = "from pkg.facts import compute\nwith open('pkg/table.py', 'w') as out:\n    out.write(str(compute([])))\n"
    marked = '# auto-generated, see the build script\nTABLE = ["a"]\n'
    view = View(head={**HEAD, "pkg/facts.py": FACTS, "pkg/table.py": marked, "tools/build_table.py": script})
    view.added = {"tools/build_table.py": {3}}

    [pointer] = generated.pointers(view, marked=["pkg/table.py"])

    assert (pointer.rule, pointer.path) == ("generated-input-changed", "tools/build_table.py")


def test_a_script_that_only_lists_the_file_and_writes_elsewhere_is_not_its_generator():
    runner = "SKIP = ['pkg/table.py']\n" + "\n" * 20 + "open('report.txt', 'w').write('ok')\n"
    marked = '# auto-generated by the build script\nTABLE = ["a"]\n'
    view = View(head={**HEAD, "pkg/table.py": marked, "tools/run.py": runner}, added={"tools/run.py": {1}})

    assert generated.pointers(view, marked=["pkg/table.py"]) == []


def test_prose_about_generated_data_and_imports_near_the_top_make_no_file_generated():
    prose = '"""\nPlot clusters\n=============\n\nShows the clusters of a toy\nset, where the data is generated with pkg.metrics.scores.\n"""\nX = 1\n'
    view = View(head={**HEAD, "examples/plot.py": prose}, added={"pkg/metrics/scores.py": {2}})

    assert generated.pointers(view, marked=["examples/plot.py"]) == []


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("pkg/banner.py", 'def banner():\n    return "do not edit"\n'),
        ("bin/banner", '#!/usr/bin/env python3\nprint("do not edit")\n'),
        ("pkg/banner.py", 'BANNER = """\nThis file is @generated.\n"""\n'),
        ("pkg/banner.py", "@generated\ndef banner(): ...\n"),  # a decorator of that name
        ("web/banner.ts", 'export const banner = () => "do not edit"\n'),
        ("cmd/banner.go", 'package main\n\nconst banner = "Code generated by us. DO NOT EDIT."\n'),
    ],
)
def test_a_text_the_program_returns_does_not_make_its_file_generated(path, source):
    view = View(head={**HEAD, path: source}, added={path: {1}})
    assert generated.pointers(view, marked=[path]) == [] and generated.header(path, source) is None


@pytest.mark.parametrize(
    ("path", "source", "line"),
    [
        ("pkg/table.py", "#!/usr/bin/env python\n# Do not edit.\nX = 1\n", 2),
        ("pkg/table.py", '"""Tables. Do not edit."""\nX = 1\n', 1),
        ("pkg/table.py", "# @generated\nX = (\n" + "    1,\n" * 40 + ")\n", 1),  # the top ends inside a statement
        ("pkg/table.py", '"""Generated by schema.py. DO NOT EDIT.\n' + "help\n" * 35 + '"""\nCOUNT = 1\n', 1),  # inside its docstring
        ("cmd/table.go", "// Code generated by stringer; DO NOT EDIT.\n\npackage main\n", 1),
        ("web/table.ts", "/*\n  Generated from the schema, do not edit\n*/\nexport const x = 1\n", 2),
        ("api/schema.yaml", "# do not edit\nopenapi: 3.0.0\n", 1),
    ],
)
def test_a_header_written_for_readers_makes_its_file_generated(path, source, line):
    found = generated.header(path, source)
    assert found is not None and found[0] == line and found[2]


def test_a_file_made_once_by_a_framework_and_edited_since_is_not_treated_as_generated():
    migration = "# Generated by Framework 3.2 on 2021-01-01\n\nOPERATIONS = []\n"
    view = View(head={**HEAD, "app/migrations/0002.py": migration}, added={"app/migrations/0002.py": {3}})

    assert generated.pointers(view, marked=["app/migrations/0002.py"]) == []


def test_a_review_flags_both_links_with_the_code_they_point_at(git_repo):
    repo = git_repo("svc")
    for path, text in {**HEAD, "tests/test_docs.py": CHECK, "pkg/facts.py": FACTS, "pkg/table.py": TABLE}.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("tests/test_docs.py", CHECK.replace('    "pkg.metrics.scores.score",\n', ""))
    repo.write("pkg/facts.py", FACTS.replace("    'b',\n", "    'b',\n    'c',\n"))
    repo.commit("change")

    found = {f["kind"]: f for f in text_links.flags(review(repo.path, "HEAD~1..HEAD"))}

    assert set(found) == {"string-link", "generated"}
    assert ("pkg/metrics/scores.py", 1, "def score(a, b):") in [
        (c["path"], c["line"], c["code"].splitlines()[0]) for c in found["string-link"]["context"] if c["code"]
    ]
    assert found["generated"]["title"].startswith("`pkg/table.py` is generated from `pkg/facts.py`")
    assert (found["string-link"]["path"], found["string-link"]["line"]) == ("tests/test_docs.py", 1)  # a head line
    assert found["string-link"]["proof"][0]["note"] == "the deleted line (base)"
    assert [(f["path"], f["line"], f["end_line"]) for f in found["string-link"]["fix_at"]] == [("pkg/metrics/scores.py", 1, 7)]
    assert [(f["path"], f["line"]) for f in found["generated"]["fix_at"]] == [("pkg/table.py", 1)]
    assert "regenerate it" in found["generated"]["fix_at"][0]["why"]


SAYS_SO = "Generated by schema.py. DO NOT EDIT."


@pytest.mark.parametrize(
    ("top", "flagged"),
    [
        (f'"""{SAYS_SO}\n\n' + "One line of help.\n" * 3 + '"""\n', True),
        (f'"""{SAYS_SO}\n\n' + "One line of help.\n" * 35 + '"""\n', True),
        (f'("""{SAYS_SO}""")\n', True),  # Python takes each of these for the docstring
        ('(\n    "Generated by schema.py. "\n    "DO NOT EDIT."\n)\n', True),
        (f'("""\n{SAYS_SO}\n' + "One line of help.\n" * 35 + '""")\n', True),
        (f'"""{SAYS_SO}"""\nif COUNT > 2:\n    print "a file for Python 2"\n', True),
        (f'# {SAYS_SO}\nif COUNT > 2:\n    print "a file for Python 2"\n', True),
        (f'"""{SAYS_SO}""".strip()\n', False),  # and this for an expression
        (f'"""A table."""\nSAID = "{SAYS_SO}"\n', False),
        (f'"""{"Ü" * 40}"""; SAID = "{SAYS_SO}"\n', False),
        ('"""A table.\n' + "One line of help.\n" * 35 + f'{SAYS_SO}"""\n', False),  # not among the first lines of the file
    ],
)
def test_an_edit_by_hand_is_flagged_where_the_file_tells_its_reader_that_it_is_generated(git_repo, top, flagged):
    repo = git_repo("svc")
    repo.write("schema.py", "FIELDS = ['a']\n")
    repo.write("table.py", f"{top}COUNT = 1\n")
    repo.commit("base")
    repo.write("table.py", f"{top}COUNT = 2\n")
    repo.commit("an edit by hand")

    found = [(flag["rule"], flag["path"]) for flag in text_links.flags(review(repo.path, "HEAD~1..HEAD"))]

    assert found == ([("text:generated-hand-edited", "table.py")] if flagged else [])


def test_a_file_whose_header_names_its_own_module_is_not_its_own_generator():
    own = "# pkg.table: do not edit the part below\nTABLE = []\n"
    view = View(head={**HEAD, "pkg/table.py": own}, added={"pkg/table.py": {2}})

    assert [p.rule for p in generated.pointers(view, marked=["pkg/table.py"])] == ["generated-hand-edited"]


def test_a_rewritten_list_gives_at_most_five_pointers_removals_first():
    names = [f"f{i}" for i in range(7)]
    module = "".join(f"def {n}():\n    pass\n" for n in names)
    base = "SKIP = [\n" + "".join(f'    "pkg.many.{n}",\n' for n in names) + "]\nCHECK = SKIP\n"
    head = 'SKIP = [\n    "pkg.many.f0",\n]\nCHECK = SKIP\n'
    view = View(
        head={"pkg/many.py": module, "tests/test_skip.py": head},
        base={"pkg/many.py": module, "tests/test_skip.py": base},
        removed={"tests/test_skip.py": set(range(3, 9))},
    )

    found = listed.pointers(view)

    assert len(found) == listed.MAX_PER_LIST
    assert all(p.side == "base" for p in found) and "pkg.many.f1" in found[0].title

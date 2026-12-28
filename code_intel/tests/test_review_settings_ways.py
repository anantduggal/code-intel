"""Where a new, changed or removed setting leads: who names it in another spelling, who handles its neighbours one by one without it, and who takes a
type that is made of the one with the new field. No link of the graph leads there."""

from __future__ import annotations

import pytest

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.review import flows, word_search
from code_intel.review.checks import Index
from code_intel.review.sources import Snapshot
from code_intel.review.ways import settings
from code_intel.review.ways.links import Around


@pytest.fixture
def places_of(git_repo):
    """(path, first line, question) of each place, for a change of *old* to *new*."""

    def of(old: dict[str, str], new: dict[str, str]) -> list[tuple[str, int, str]]:
        repo = git_repo("shop")
        for path, text in old.items():
            repo.write(path, text)
        repo.commit("before")
        for path, text in new.items():
            repo.write(path, text)
        repo.commit("after")
        with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
            assert report.context is not None
            return [(place.path, place.lines[0], place.question) for place in settings.places(report.context, Around(report.context))]

    return of


TS = "export type Base = {\n  strokeColor: string\n  strokeWidth: number\n}\n\nexport type Line = Base & {\n  pointList: number[]\n}\n"
COPY = (
    "import type { Line } from './types'\n\nexport const copyStyle = register({\n  perform: (from: Line, to: Line) => ({\n    ...to,\n"
    "    strokeColor: from.strokeColor,\n    strokeWidth: from.strokeWidth,\n  }),\n})\n"
)
KNOWS = "export const draw = (l) => [l.strokeColor, l.strokeWidth, l.arrowHead]\n"
GO = "package shop\n\ntype Options struct {\n\tMaxItems int\n\tFreeShipping bool\n}\n"
RELOAD = "package shop\n\nfunc reload(old, now *Options) {\n\told.MaxItems = now.MaxItems\n\told.FreeShipping = now.FreeShipping\n}\n"
OTHER = "package shop\n\ntype Parcel struct {\n\tMaxItems int\n\tFreeShipping bool\n}\n\nfunc pack(p *Parcel) bool {\n\treturn p.FreeShipping && p.MaxItems > 1\n}\n"


def test_who_copies_the_neighbours_of_a_new_field_and_not_the_new_one_is_asked(places_of):
    """The field stands in a type that is made of another one, whose fields count as neighbours. Who names the new one is not asked."""
    found = places_of(
        {"types.ts": TS, "copy.ts": COPY, "draw.ts": KNOWS}, {"types.ts": TS.replace("number[]\n", "number[]\n  arrowHead: string\n")}
    )
    question = "handles strokeColor, strokeWidth of Line, and not the new `arrowHead`: does it have to know that?"
    assert found == [("copy.ts", 6, question)], found


def test_what_the_graph_links_to_a_type_is_left_to_it(places_of):
    """The fields of one function are another type's by these names, and those of the other are asked about by the links (test_review_start.py). The
    other type itself has fields of the same names, and nothing to do with this one."""
    found = places_of(
        {"go.mod": "module shop\n", "options.go": GO, "reload.go": RELOAD, "parcel.go": OTHER},
        {"options.go": GO.replace("\tFreeShipping bool\n", "\tFreeShipping bool\n\tMinWeight int\n")},
    )
    assert found == [], found


EDGES = "class Edges:\n    def __init__(self):\n        self.leads = 1\n        self.target = 2\n"
#: Who has the names of two fields: only code that has to do with the type is asked.
HAS_THE_WORDS = {
    "words of a docstring": ('def scan():\n    """The target to which a link leads."""\n    return 1\n', []),
    "names of its own": ("def scan(target):\n    leads = [target]\n    return leads, target\n", []),
    "an object that nobody typed": ("def scan(x):\n    return x.leads, x.target\n", []),
    "a file that takes the class in": (
        "from edges import Edges\n\n\ndef copy(x):\n    return dict(leads=x.leads, target=x.target), Edges\n",
        [5],
    ),
}


@pytest.mark.parametrize(("use", "lines"), HAS_THE_WORDS.values(), ids=HAS_THE_WORDS)
def test_only_code_that_has_to_do_with_the_type_is_asked_about_its_new_field(places_of, use, lines):
    found = places_of({"edges.py": EDGES, "scan.py": use}, {"edges.py": EDGES + "        self.sure = 3\n"})
    assert [line for path, line, question in found if path == "scan.py" and "of Edges" in question] == lines, found


def test_family_links_are_looked_up_only_for_blocks_with_two_neighbours(places_of, monkeypatch):
    seen = set()
    shares_type = settings._has_to_do_with

    def checked(ix, links, family, block):
        if block.path == "scan.py":
            seen.add(block.of)
        return shares_type(ix, links, family, block)

    monkeypatch.setattr(settings, "_has_to_do_with", checked)
    use = "from edges import Edges\n\n"
    use += "".join(f"def read_{n}():\n    return dict({word}=1)\n\n" for n, word in enumerate(["leads", "target"] * 8))
    use += "def both():\n    return dict(leads=1, target=2), Edges\n"
    found = places_of({"edges.py": EDGES, "scan.py": use}, {"edges.py": EDGES + "        self.sure = 3\n"})
    assert len(found) == 1 and "of Edges" in found[0][2]
    assert seen == {"both"}


def test_a_setting_is_found_in_every_spelling(places_of):
    cli = "import argparse\n\n\ndef parser():\n    p = argparse.ArgumentParser()\n    p.add_argument('--max-items')\n    return p\n"
    run = "import os\n\n\ndef run(args):\n    return args.no_capture or os.environ.get('NO_CAPTURE')\n"
    found = places_of(
        {"cli.py": cli.replace("--max-items", "--no-capture"), "run.py": run},
        {"cli.py": cli},
    )
    assert [row[:2] for row in found] == [("run.py", 5)] and "`--no-capture`, which the change takes away at cli.py:6" in found[0][2], found


def test_each_setting_needs_its_own_search_match(places_of):
    cli = "def parse(parser):\n    parser.add_argument('--timeout')\n    parser.add_argument('--max-tries')\n    parser.add_argument('--___')\n"
    uses = "def run():\n    return _timeout or max_tries or ___\n\ndef actual():\n    return timeout\n"
    found = places_of({"cli.py": cli, "run.py": uses}, {"cli.py": "def parse(parser):\n    pass\n"})
    assert [line for path, line, question in found if path == "run.py" and "`--timeout`" in question] == [5]
    assert [line for path, line, question in found if path == "run.py" and "`--max-tries`" in question] == [2]
    assert all("`--___`" not in question for _, _, question in found)


def test_the_same_setting_can_match_git_later_on_the_line(places_of):
    cli = "def parse(parser):\n    parser.add_argument('--timeout')\n"
    uses = "def run():\n    return _timeout" + " " * 2_001 + "# timeout\n"
    found = places_of({"cli.py": cli, "run.py": uses}, {"cli.py": "def parse(parser):\n    pass\n"})
    assert [(path, line) for path, line, question in found if "`--timeout`" in question] == [("run.py", 2)]


def test_option_limit_counts_unchanged_blocks_instead_of_lines(places_of):
    cli = "def parse(parser):\n    parser.add_argument('--timeout')\n"
    readers = "def many():\n" + "    read('TIMEOUT')\n" * 20
    readers += "\n".join(f"\ndef read_{index}():\n    read('TIMEOUT')\n" for index in range(11))
    found = places_of(
        {"cli.py": cli, "readers.py": readers},
        {"cli.py": "def parse(parser):\n    pass\n", "readers.py": readers + "\ndef added():\n    read('TIMEOUT')\n"},
    )
    assert len([question for path, _, question in found if path == "readers.py" and "`--timeout`" in question]) == 12


def test_settings_search_leaves_tests_and_text_at_git(places_of, monkeypatch):
    kept = {
        "contest.py",
        "testing.py",
        "src/latest/x.py",
        "src/attesting/x.py",
        "src/Testing/x.py",
        "a/test_x/y.py",
        "docs.py",
        "mydocs/x.py",
        "x.test.js",
        "x_test.rs",
    }
    omitted = {"src/testing/x.py", "tests/x.py", "test_x.py", "x.test.ts", "conftest.py", "docs/x.py", "Docs/x.py"}
    omitted |= {f"tests/{idx}/case.py" for idx in range(16)} | {f"notes/part{idx}.md" for idx in range(16)}
    cli = "def parse(parser):\n    parser.add_argument('--no-capture')\n"
    lines = "read('NO_CAPTURE')\n"
    searched = []
    real_git = word_search.git

    def raw(folder, *args, **kwargs):
        found = real_git(folder, *args, **kwargs)
        if args[:1] == ("grep",) and isinstance(found, bytes) and b"NO_CAPTURE" in found:
            searched.append(found)
        return found

    monkeypatch.setattr(word_search, "git", raw)
    ordinary = places_of({"cli.py": cli, **dict.fromkeys(kept, lines)}, {"cli.py": cli.replace("no-capture", "limit")})
    extra = places_of({"cli.py": cli, **dict.fromkeys(kept | omitted, lines)}, {"cli.py": cli.replace("no-capture", "limit")})
    assert extra == ordinary and {path for path, _, _ in extra} == kept
    assert len(searched) == 2
    assert all(b":" + path.encode() + suffix not in searched[1] for path in omitted for suffix in (b"\0", b"\n"))
    assert searched[0].count(b"NO_CAPTURE") == searched[1].count(b"NO_CAPTURE") == len(kept)


def test_who_takes_a_type_that_is_made_of_the_one_with_the_new_field_is_asked(places_of):
    """It is handed the new option, too, and drops it without a word."""
    base = "export interface HandlerOptions {\n  router: string\n}\n"
    socket = (
        "import type { HandlerOptions } from './http'\n\nexport type SocketOptions = HandlerOptions & {\n  keepAlive?: boolean\n}\n\n"
        "export function serve(options: SocketOptions) {\n  return options.router\n}\n"
    )
    either = "import type { HandlerOptions } from './http'\n\nexport type Either = string | HandlerOptions\n\nexport function tell(it: Either) {\n  return it\n}\n"
    found = places_of(
        {"http.ts": base, "socket.ts": socket, "either.ts": either},
        {"http.ts": base.replace("string\n", "string\n  maxBatchSize?: number\n")},
    )
    question = "takes a SocketOptions, which has the new `maxBatchSize` of HandlerOptions, too: does it honour that?"
    assert found == [("socket.ts", 7, question)], found


@pytest.mark.parametrize("type_count", [250, 500])
def test_settings_filters_a_name_bucket_once_for_the_side(tmp_path, monkeypatch, type_count):
    class CountedNodes(list):
        visits = 0

        def __iter__(self):
            for node in super().__iter__():
                self.visits += 1
                yield node

    class CountedType(Node):
        path_reads = 0

        def __getattribute__(self, name):
            if name == "file_path":
                CountedType.path_reads += 1
            return super().__getattribute__(name)

    snap = Snapshot("head", "head", tmp_path, KnowledgeGraph())
    ix = Index(snap)
    candidates = CountedNodes()
    for number in range(type_count):
        path = f"candidate{number}.ts"
        candidates.append(CountedType(f"{path}:Parent:Class", "Parent", NodeKind.CLASS, path))
        candidates.append(Node(f"{path}:Parent:Function", "Parent", NodeKind.FUNCTION, path))
    ix.by_name["Parent"] = candidates
    checked = []
    is_test = ix.is_test

    def checked_once(node):
        checked.append(node.id)
        return is_test(node)

    monkeypatch.setattr(ix, "is_test", checked_once)
    headers = []
    for number in range(100):
        path = f"header{number}.ts"
        name = f"Child{number}"
        snap._lines[path] = [f"interface {name} extends Parent {{}}"]
        headers.append(Node(f"{path}:{name}:Interface", name, NodeKind.INTERFACE, path, start_line=1))

    assert settings._named_first(ix, headers[0]) == []
    assert candidates.visits == len(candidates)
    assert CountedType.path_reads == 2 * type_count
    for family in headers[1:6]:
        assert settings._made_of(ix, family) == {family.id}
    assert all(settings._named_first(ix, header) == [] for header in headers)
    assert candidates.visits == len(candidates)
    assert len(checked) == len(set(checked)) == type_count
    assert CountedType.path_reads == 2 * type_count


def test_header_resolution_preserves_local_order_and_unique_cross_file_match(tmp_path):
    snap = Snapshot("head", "head", tmp_path, KnowledgeGraph())
    ix = Index(snap)
    shared = Node("elsewhere.ts:Parent:Class", "Parent", NodeKind.CLASS, "elsewhere.ts")
    local_late = Node("local.ts:Z.Parent:Interface", "Parent", NodeKind.INTERFACE, "local.ts")
    local_early = Node("local.ts:A.Parent:Class", "Parent", NodeKind.CLASS, "local.ts")
    unique = Node("main.ts:Unique:TypeAlias", "Unique", NodeKind.TYPE_ALIAS, "main.ts")
    flagged = Node("fixture.ts:Unique:Class", "Unique", NodeKind.CLASS, "fixture.ts", is_test=True)
    test_path = Node("tests/type.ts:Unique:Class", "Unique", NodeKind.CLASS, "tests/type.ts")
    ix.by_name.update(Parent=[shared, local_late, local_early], Unique=[test_path, unique, flagged])
    for path, expected in (("local.ts", [local_late, local_early, unique]), ("consumer.ts", [unique])):
        snap._lines[path] = ["type Child = Parent & Unique & {}"]
        node = Node(f"{path}:Child:TypeAlias", "Child", NodeKind.TYPE_ALIAS, path, start_line=1)
        assert settings._named_first(ix, node) == expected

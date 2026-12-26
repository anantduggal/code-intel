"""Where a new, changed or removed setting leads: who names it in another spelling, who handles its neighbours one by one without it, and who takes a
type that is made of the one with the new field. No link of the graph leads there."""

from __future__ import annotations

import pytest

from code_intel.review import flows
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


def test_a_setting_is_found_in_every_spelling(places_of):
    cli = "import argparse\n\n\ndef parser():\n    p = argparse.ArgumentParser()\n    p.add_argument('--max-items')\n    return p\n"
    run = "import os\n\n\ndef run(args):\n    return args.no_capture or os.environ.get('NO_CAPTURE')\n"
    found = places_of(
        {"cli.py": cli.replace("--max-items", "--no-capture"), "run.py": run},
        {"cli.py": cli},
    )
    assert [row[:2] for row in found] == [("run.py", 5)] and "`--no-capture`, which the change takes away at cli.py:6" in found[0][2], found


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

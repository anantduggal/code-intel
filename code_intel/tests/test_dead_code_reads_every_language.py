"""What is confirmed dead is read nowhere, in every language that gets the verdict (docs/dead-code.md).

Each project uses every one of its symbols, each in another way. ``unused`` is added to it: nothing names it but itself, and a local
variable of the same name in another function. That one is confirmed, and nothing else."""

import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from tree_sitter import Parser

from code_intel.cli import cli
from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.review.snapshot import build_graph
from code_intel.tests.differential import Repo, load
from pipeline.dead_code import detect_dead_code
from pipeline.languages.base import uses_are_resolved
from pipeline.references import names_read
from pipeline.ts_parser import TSX_LANGUAGE, found_in

USED = {
    "javascript": {
        "package.json": '{"name": "shop", "main": "index.js"}\n',
        "index.js": (
            "function first(a) { return a }\nfunction second(a) { return a }\nfunction third(a) { return a }\nfunction fourth(a) { return a }\n"
            "const table = { first, other: second }\nconst how = 'first'\nconsole.log(table[how](1), [third].map((f) => f(2)), (true ? fourth : null)(3))\n"
        ),
    },
    "python": {
        "main.py": (
            "class Options:\n    def label(self):\n        return 'x'\n\n\ndef build() -> Options:\n    return Options()\n\n\n"
            "if __name__ == '__main__':\n    print(build().label())\n"
        ),
    },
    "typescript": {
        "package.json": '{"name": "shop", "main": "src/index.ts"}\n',
        "src/index.ts": (
            "import { load } from './load'\n\nabstract class Named {\n  label(): string { return this.shown() + this.size }\n"
            "  protected abstract shown(): string\n  get size(): number { return 1 }\n}\n\n"
            "class Options extends Named {\n  constructor(readonly name: string) { super() }\n"
            "  protected shown(): string { return this.name }\n}\n\nfunction build(): Options { return new Options('x') }\n\n"
            "function loud(text: string): string { return text }\n\nfunction calm(text: string): string { return text }\n\n"
            "const how = { loud, other: calm }\n\nconsole.log(build().label(), how, load('./one.contract.ts'))\n"
        ),
        "src/load.ts": (
            "export async function load(path: string) {\n  const module = await import(new URL(path, import.meta.url).href)\n  return module.operations\n}\n"
        ),
        "src/one.contract.ts": "export const operations = { one: 1 }\n",
        "src/page.tsx": "function Title() { return <h1>x</h1> }\nfunction row(n: number) { return <Title key={n} /> }\nconsole.log([1].map(row))\n",
    },
}
#: names itself only; and a function in which another thing has its name
UNUSED = {
    "javascript": (
        "spare.js",
        "function unused(n) { return n > 0 ? unused(n - 1) : 0 }\nfunction shown(unused) { return [unused] }\nconsole.log(shown(1))\n",
    ),
    "python": ("spare.py", "def unused(n):\n    return unused(n - 1) if n else 0\n"),
    "typescript": (
        "src/spare.ts",
        "function unused(n: number): number { return n > 0 ? unused(n - 1) : 0 }\nfunction shown(unused: number) { return [unused] }\nconsole.log(shown(1))\n",
    ),
}


def _dead(tmp_path: Path, files: dict[str, str]) -> dict[str, str]:
    """name -> how it is dead"""
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    graph = build_graph(tmp_path, sorted(files))
    judged = [n for n in graph.iter_nodes() if n.kind in (NodeKind.CLASS, NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CONSTANT)]
    assert judged
    return {
        n.id.split(":")[1]: (n.metadata or {}).get("dead_detail", "") for n in judged if (n.metadata or {}).get("dead_status") == "dead"
    }


@pytest.mark.parametrize("language", sorted(USED))
def test_what_is_used_is_not_dead(tmp_path: Path, language: str) -> None:
    assert _dead(tmp_path, USED[language]) == {}


@pytest.mark.parametrize("language", sorted(USED))
def test_what_only_names_itself_is_confirmed(tmp_path: Path, language: str) -> None:
    path, text = UNUSED[language]
    files = USED[language] | {path: text}
    dead = _dead(tmp_path, files)
    assert dead == {"unused": dead.get("unused", "not dead")} and dead["unused"] == "confirmed"


NAMES, USES = "0 name reads outside its definition", "0 uses outside its definition (each use is resolved, not searched by its name)"
PROOF = {
    "python": ({"main.py": "def unused():\n    return 1\n"}, NAMES),
    "typescript": ({"package.json": '{"name": "shop"}\n', "main.ts": "function unused() { return 1 }\n"}, NAMES),
    "go": ({"go.mod": "module shop\n\ngo 1.22\n", "main.go": "package main\n\nfunc main() {}\n\nfunc unused() int { return 1 }\n"}, USES),
    "rust": (
        {
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/main.rs": "fn main() {}\n\nfn unused() -> i32 { 1 }\n",
        },
        USES,
    ),
    "c": ({"main.c": "static int unused(void) { return 1; }\n\nint main(void) { return 0; }\n"}, USES),
    "cpp": ({"main.cpp": "static int unused() { return 1; }\n\nint main() { return 0; }\n"}, USES),
}


@pytest.mark.parametrize("language", PROOF)
def test_the_evidence_says_how_uses_were_looked_for(tmp_path: Path, language: str) -> None:
    files, proof = PROOF[language]
    repo = Repo(tmp_path / "repo")
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    changed = list(files)[-1]
    for more in ([], ["--incremental"]):
        if more:  # another line in the file, and the proof is still there
            repo.write(changed, files[changed] + "\n")
            repo.commit("change")
        done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(tmp_path / "out" / "graph.db"), *more])
        assert done.exit_code == 0, done.output
        said = {n.name: (n.metadata or {}).get("dead_evidence", "") for n in load(tmp_path / "out" / "graph.db").iter_nodes()}
        assert proof in said["unused"].split("; "), said["unused"]


def test_without_a_proof_there_is_no_verdict(tmp_path: Path) -> None:
    """A language plug-in from outside that traces calls, and does not say that it finds the other uses."""
    graph = KnowledgeGraph()
    for name, kind in (("a.zig", NodeKind.FILE), ("run", NodeKind.FUNCTION)):
        graph.add_node(
            Node(id=f"src/a.zig:{name}:{kind}", name=name, kind=kind, file_path="src/a.zig", start_line=1, end_line=2, metadata={})
        )
    run = graph.get_node(f"src/a.zig:run:{NodeKind.FUNCTION}")
    assert run is not None
    detect_dead_code(graph, tmp_path)
    assert "dead_status" not in (run.metadata or {})
    uses_are_resolved(graph, ["src/a.zig"])
    detect_dead_code(graph, tmp_path)
    assert (run.metadata or {})["dead_status"] == "dead"


EXPORTED = {
    "by_its_name": ("export { quote }", "import { quote } from './quote'\nconsole.log([quote])\n"),
    "with_another_name": ("export { quote as total }", "import { total } from './quote'\nconsole.log([total])\n"),
    "as_the_default": ("export default quote", "import Home from './quote'\nconsole.log([Home])\n"),
    "as_the_default_in_a_list": ("export { quote as default }", "import Home from './quote'\nconsole.log([Home])\n"),
    "by_a_member": ("export { quote }", "import * as all from './quote'\nconsole.log([all.quote])\n"),
    "by_the_whole_module": ("export { quote }", "import * as all from './quote'\nconsole.log(Object.values(all))\n"),
}


@pytest.mark.parametrize("name", EXPORTED)
def test_what_a_line_exports_is_dead_until_another_file_takes_it(tmp_path: Path, name: str) -> None:
    line, use = EXPORTED[name]
    files = {
        "package.json": '{"name": "shop"}\n',
        "src/quote.ts": f"export const kept = 1\nfunction quote() {{ return 1 }}\nfunction spare() {{ return 2 }}\n{line}\n",
        "src/kept.ts": "import { kept } from './quote'\nconsole.log(kept)\n",  # a file that no code imports may be loaded by a tool
    }
    assert _dead(tmp_path / "used", files | {"src/use.ts": use}) == {"spare": "confirmed"}
    # with another name nothing says ``quote`` where an import is not resolved, so it stays alive
    alone = {"quote": "confirmed", "spare": "confirmed"} if line == "export { quote }" else {"spare": "confirmed"}
    assert _dead(tmp_path / "alone", files) == alone


MODULE = {  # how it exports -> its text
    "at_once": "export function quote() {\n  return 1\n}\nexport const LIMIT = 5\nexport class Cart {}\nfunction spare() {\n  return 2\n}\n",
    "by_a_line": "function quote() {\n  return 1\n}\nconst LIMIT = 5\nclass Cart {}\nexport { quote, LIMIT, Cart }\nfunction spare() {\n  return 2\n}\n",
}
WHOLE = {  # how a file uses what a module exports, without naming it
    "every_value": "import * as all from './x'\nconsole.log(Object.values(all))\n",
    "in_an_object": "import * as all from './x'\nconsole.log({ all })\n",
    "spread": "import * as all from './x'\nconsole.log({ ...all })\n",
    "a_computed_name": "import * as all from './x'\nconsole.log(all[process.argv[2] as 'quote'])\n",
    "exported": "import * as all from './x'\nexport { all }\n",
    "through_an_index": "import * as all from './index'\nconsole.log(Object.values(all))\n",
    "through_an_index_with_a_name": "import { inner } from './index'\nconsole.log(Object.values(inner))\n",
    "the_rest": "import * as all from './x'\nconst { Cart, ...more } = all\nconsole.log(Cart, more)\n",
    "loaded": "console.log(Object.values(await import('./x')))\n",
    "loaded_into_a_variable": "const all = await import('./x')\nconsole.log(Object.values(all))\n",
    "loaded_then": "import('./x').then((all) => console.log(Object.values(all)))\n",
    "loaded_into_a_variable_that_is_there": "let all\nall = await import('./x')\nconsole.log(Object.values(all))\n",
    "loaded_then_by_a_function": "import('./x').then(console.log)\n",
    "loaded_by_a_function": "const load = () => import('./x')\nload().then(console.log)\n",
    "required": "console.log(Object.values(require('./x')))\n",
    "required_by_an_import": "import all = require('./x')\nconsole.log(Object.values(all))\n",
}
INDEX = "export * from './x'\nexport * as inner from './x'\n"


@pytest.mark.parametrize("text", MODULE)
@pytest.mark.parametrize("name", WHOLE)
def test_a_module_that_is_used_as_a_whole(tmp_path: Path, name: str, text: str) -> None:
    files = {"package.json": '{"name": "shop", "type": "module"}\n', "src/x.ts": MODULE[text], "src/use.ts": WHOLE[name]}
    if "index" in WHOLE[name]:
        files["src/index.ts"] = INDEX
    assert _dead(tmp_path, files) == {"spare": "confirmed"}


NAMED = {  # these say what they take
    "a_member": "import * as all from './x'\nconsole.log(all.quote(), all.Cart)\n",
    "a_member_by_a_text": "import * as all from './x'\nconsole.log(all['quote'](), all.Cart)\n",
    "a_member_through_an_index": "import * as all from './index'\nconsole.log(all.quote(), all.Cart)\n",
    "taken_apart": "import * as all from './x'\nconst { quote, Cart: other } = all\nconsole.log(quote, other)\n",
    "loaded": "const { quote, Cart } = await import('./x')\nconsole.log(quote, Cart)\n",
    "loaded_into_a_variable": "const all = await import('./x')\nconsole.log(all.quote(), all.Cart)\n",
    "loaded_into_a_variable_that_is_there": "let all: any\nall = await import('./x')\nconsole.log(all.quote(), all.Cart)\n",
    "loaded_into_variables_that_are_there": "let quote, other\n;({ quote, Cart: other } = await import('./x'))\nconsole.log(quote, other)\n",
    "named_in_a_type": "import { quote } from './x'\nlet cart: import('./x').Cart\nconsole.log(quote(), cart)\n",
    "loaded_then": "import('./x').then((all) => console.log(all.quote(), all.Cart))\n",
    "loaded_then_taken_apart": "import('./x').then(({ quote, Cart }) => console.log(quote, Cart))\n",
    "required": "const all = require('./x')\nconsole.log(all.quote(), all.Cart)\n",
    "required_by_an_import": "import all = require('./x')\nconsole.log(all.quote(), all.Cart)\n",
}


@pytest.mark.parametrize("text", MODULE)
@pytest.mark.parametrize("name", NAMED)
def test_a_module_of_which_only_some_is_used(tmp_path: Path, name: str, text: str) -> None:
    files = {"package.json": '{"name": "shop", "type": "module"}\n', "src/x.ts": MODULE[text], "src/use.ts": NAMED[name]}
    if "index" in NAMED[name]:
        files["src/index.ts"] = "export * from './x'\n"
    assert _dead(tmp_path, files) == {"spare": "confirmed", "LIMIT": "confirmed"}


NAMED_IN_TYPES_ALONE = {
    "imported": "import type { quote, Cart } from './x'\nlet one: typeof quote\nlet cart: Cart\nconsole.log(one, cart)\n",
    "imported_as_a_whole": "import type * as all from './x'\nlet one: typeof all.quote\nlet cart: all.Cart\nconsole.log(one, cart)\n",
    "with_its_module": "let one: typeof import('./x').quote\nlet cart: import('./x').Cart\nconsole.log(one, cart)\n",
}


@pytest.mark.parametrize("text", MODULE)
@pytest.mark.parametrize("name", NAMED_IN_TYPES_ALONE)
def test_a_module_that_only_types_name_is_loaded_by_nobody_here(tmp_path: Path, name: str, text: str) -> None:
    """The compiler takes types out: the program has no load of ``./x``, in whichever of the three ways it is written. If its code runs, something
    that is not seen here loads it, and that can read ``LIMIT``, too, which is exported. ``spare`` is not."""
    files = {"package.json": '{"name": "shop", "type": "module"}\n', "src/x.ts": MODULE[text], "src/use.ts": NAMED_IN_TYPES_ALONE[name]}
    assert _dead(tmp_path, files) == {"spare": "confirmed"}


def test_an_index_names_what_it_passes_on(tmp_path: Path) -> None:
    files = {"package.json": '{"name": "shop"}\n', "src/x.ts": MODULE["by_a_line"], "src/index.ts": "export { quote, Cart } from './x'\n"}
    assert _dead(tmp_path, files) == {"spare": "confirmed", "LIMIT": "confirmed"}


@pytest.mark.parametrize(
    "text", ["function quote() { return 1 } export default quote\n", "function quote() {\n  return 1\n} export default quote\n"]
)
def test_an_export_on_the_line_of_its_function(tmp_path: Path, text: str) -> None:
    files = {
        "package.json": '{"name": "shop"}\n',
        "src/quote.ts": text,
        "src/two.ts": "function used() { return 1 } function spare() { return 2 } export default used\n",
    }
    assert _dead(tmp_path, files) == {"spare": "confirmed"}


def test_several_definitions_on_one_line(tmp_path: Path) -> None:
    """A read is known by its line: where two stand there, it may be the other one that reads."""
    files = {
        "package.json": '{"name": "shop"}\n',
        "lib.ts": "export class Shop { get size() { return 1 } show() { return this.size } }\n"
        "export class Job { go() { this.run() } run() {} }\nexport class Send extends Job { run() { log() } }\nfunction log() {}\n",
        "use.ts": "import { Send, Shop } from './lib'\nexport function main() { new Shop().show(); new Send().go() }\nmain()\n",
    }
    assert _dead(tmp_path, files) == {}


def test_scripts_share_their_names(tmp_path: Path) -> None:
    """Without import and export a page's scripts see each other's functions."""
    files = {
        "index.html": "<script src=a.js></script><script src=b.js></script>\n",
        "a.js": "function open() { return 1 }\nfunction spare() { return 2 }\n",
        "b.js": "setTimeout(open)\n",
    }
    assert _dead(tmp_path, files) == {"spare": "confirmed"}


def test_a_module_names_what_a_script_defines(tmp_path: Path) -> None:
    files = {
        "package.json": '{"name": "shop"}\n',
        "global.ts": "function charge() { return 1 }\nfunction spare() { return 2 }\n",
        "module.ts": "export const checkout = [charge]\nconsole.log(checkout[0]())\n",
    }
    assert _dead(tmp_path, files) == {"spare": "confirmed"}


COMPUTED = {
    "a_template": "new Invoice()[`refund`]()",
    "the_start_in_a_template": "const kind = process.argv[2]\nnew Invoice()[`ref${kind}`]()",
    "the_start_in_a_text": "const kind = process.argv[2]\nnew Invoice()['ref' + kind]()",
    "start_and_end": "const kind = process.argv[2]\nnew Invoice()['re' + kind + 'nd']()",
    "a_letter_by_its_number": r"new Invoice()['re\u0066und']()",
    "a_letter_by_its_number_in_a_template": r"new Invoice()[`re\x66und`]()",
    "a_start_with_a_letter_by_its_number": "const kind = process.argv[2]\n" + r"new Invoice()['r\u{65}f' + kind]()",
    "a_member_with_a_letter_by_its_number": r"new Invoice().re\u0066und()",
}


@pytest.mark.parametrize("name", COMPUTED)
def test_a_member_whose_name_is_computed(tmp_path: Path, name: str) -> None:
    files = {
        "package.json": '{"name": "shop"}\n',
        "src/invoice.ts": f"class Invoice {{\n  refund() {{ return 1 }}\n  spare() {{ return 2 }}\n}}\n{COMPUTED[name]}\n",
    }
    assert _dead(tmp_path, files) == {"Invoice.spare": "confirmed"}


def test_a_computed_member_of_its_own_class_only(tmp_path: Path) -> None:
    """``this["on" + kind]`` reaches the class and its family, no method that begins so elsewhere."""
    text = "class Page {\n  onOpen() { return 1 }\n  run(kind: string) { return this['on' + kind]() }\n}\nnew Page().run('Open')\n"
    files = {
        "package.json": '{"name": "shop"}\n',
        "src/page.ts": text,
        "src/other.ts": "class Other {\n  onSpare() { return 1 }\n}\nnew Other()\n",
    }
    assert _dead(tmp_path, files) == {"Other.onSpare": "confirmed"}


DEFAULT = {
    "in_a_list": "import Home from './x'\nconsole.log([Home])\n",
    "lazy": "const Home = lazy(() => import('./x'))\nfunction lazy(load: unknown) { return load }\nconsole.log(Home)\n",
    "by_then": "import('./x').then((m) => m.default)\n",
    "passed_on": "export { default } from './x'\n",
    "passed_on_with_a_name": "export { default as Home } from './x'\n",
    "the_whole_module": "import * as x from './x'\nconsole.log(x)\n",
}


@pytest.mark.parametrize("name", DEFAULT)
def test_a_default_export_that_another_file_imports(tmp_path: Path, name: str) -> None:
    """The importer gives it a name of its own, so its name stands nowhere else."""
    files = {
        "package.json": '{"name": "shop"}\n',
        "src/x.tsx": "export default function Page() {\n  return 1\n}\nfunction spare() {\n  return 2\n}\n",
        "src/y.tsx": "export default function lonely() {\n  return 1\n}\n",
        "src/use.tsx": DEFAULT[name],
    }
    assert _dead(tmp_path, files) == {"spare": "confirmed"}
    lonely = next(n for n in build_graph(tmp_path, sorted(files)).iter_nodes() if n.name == "lonely")
    assert (lonely.metadata or {})["dead_detail"] == "file_not_imported"


def test_a_class_that_is_the_default_export(tmp_path: Path) -> None:
    files = {"package.json": '{"name": "shop"}\n', "src/x.ts": "export default class Cart {\n  total() {\n    return 1\n  }\n}\n"}
    files["src/use.ts"] = "import Home from './x'\nconsole.log([Home].map((c) => new c().total()))\n"
    assert _dead(tmp_path, files) == {}


@pytest.mark.parametrize("path", ["shop.py", "shop.ts"])
def test_a_function_that_names_itself_often_and_is_used_below(tmp_path: Path, path: str) -> None:
    own = "".join(f"    if n == {i}: return again\n" if path.endswith(".py") else f"  if (n == {i}) return again\n" for i in range(12))
    text = (
        f"def again(n):\n{own}\n\nprint([again])\n"
        if path.endswith(".py")
        else f"function again(n: number) {{\n{own}}}\nconsole.log([again])\n"
    )
    assert _dead(tmp_path, {"package.json": '{"name": "shop"}\n', path: text}) == {}


def _seconds(text: str, own: dict[str, bool]) -> tuple[dict[str, list[int]], float]:
    source = text.encode()
    tree = Parser(TSX_LANGUAGE).parse(source)
    start = time.process_time()
    return names_read(tree, source, own, found_in(tree))[0], time.process_time() - start


def test_a_large_file_is_read_in_time() -> None:
    """One function around ten thousand statements, and a bundle of many functions: what grows with the square of a file takes minutes."""
    body = "\n".join(f"  var v{i} = get(v{max(0, i - 1)}, get);" for i in range(10_000))
    reads, seconds = _seconds(f"function get(a) {{ return a }}\n(function (get) {{\n{body}\n}})(get);\n", {"get": False})
    assert reads["get"] == [10_003] and seconds < 2
    bundle = "".join(f"function f{i}(get, e) {{\n  var n = get(e, f{i // 2});\n  return n;\n}}\n" for i in range(12_000))
    reads, seconds = _seconds(f"import 'x';\n{bundle}", {f"f{i}": False for i in range(12_000)})
    assert reads["f5999"] == [47_995, 47_999] and "f11999" not in reads and seconds < 2


def test_the_same_text_gives_the_same_names_in_the_same_order() -> None:
    """tree-sitter gives what a query finds in another order at each parse. An update keeps the graph that a fresh build gives."""
    text = "".join(f"import {{ a{i} }} from './m{i}'\nexport const c{i} = a{i}.d{i}(c{i // 2})\n" for i in range(50))
    assert len({str(_seconds(text, {f"c{i}": False for i in range(50)})[0]) for _ in range(5)}) == 1


def test_a_name_in_a_type_hides_nothing(tmp_path: Path) -> None:
    text = "function quote(s: string) { return s }\nexport function make() {\n  const f: (quote: string) => void = quote\n  return f\n}\nmake()\n"
    assert _dead(tmp_path, {"package.json": '{"name": "shop"}\n', "src/make.ts": text}) == {}


def _much_more(repo: Repo) -> None:
    """Of a small project an update builds everything anew."""
    for i in range(40):
        repo.write(f"src/more{i}.ts", "console.log(1)\n")


def test_an_update_reads_the_names_of_a_changed_file(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name": "shop"}\n')
    repo.write("src/quote.ts", "export const quotes = { quote() { return 1 } }\nexport function spare() { return 2 }\n")
    repo.write("src/user.ts", "import { quotes } from './quote'\nconsole.log(quotes)\n")
    _much_more(repo)
    repo.commit("base")
    said = []
    for text in (
        None,
        "import { quotes } from './quote'\nconst one = { spare: 1 }\nconsole.log(quotes, one.spare)\n",
        "import { quotes } from './quote'\nconsole.log(quotes)\n",
    ):
        if text is not None:
            repo.write("src/user.ts", text)
            repo.commit("change")
        done = CliRunner().invoke(
            cli,
            [
                "build",
                "--repo",
                str(repo.path),
                "--db",
                str(tmp_path / "out" / "graph.db"),
                *(["--incremental", "--verbose"] if text else []),
            ],
        )
        assert done.exit_code == 0 and "falling back" not in done.output, done.output
        nodes = load(tmp_path / "out" / "graph.db").iter_nodes()
        said.append(next((n.metadata or {})["dead_status"] for n in nodes if n.name == "spare"))
    assert said == ["dead", "alive", "dead"]


def test_an_update_knows_the_new_name_of_a_default_export(tmp_path: Path) -> None:
    """Only the file that exports changes; the one that imports it stays as it was."""
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name": "shop"}\n')
    repo.write("src/use.ts", "import Home from './x'\nconsole.log([Home])\n")
    _much_more(repo)
    for name, more in (("First", ()), ("Second", ("--incremental", "--verbose"))):
        repo.write("src/x.ts", f"export default function {name}() {{\n  return 1\n}}\n")
        repo.commit(name)
        done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(tmp_path / "out" / "graph.db"), *more])
        assert done.exit_code == 0 and "falling back" not in done.output, done.output
        nodes = load(tmp_path / "out" / "graph.db").iter_nodes()
        assert {n.name: (n.metadata or {})["dead_status"] for n in nodes if n.kind == NodeKind.FUNCTION} == {name: "alive"}

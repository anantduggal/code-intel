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
from code_intel.review.snapshot import build_graph
from code_intel.tests.differential import Repo, load
from pipeline.references import names_read
from pipeline.ts_parser import TSX_LANGUAGE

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
        "export function unused(n: number): number { return n > 0 ? unused(n - 1) : 0 }\nfunction shown(unused: number) { return [unused] }\nconsole.log(shown(1))\n",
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


EXPORTED = {
    "with_another_name": "export { quote as publicQuote }",
    "by_its_name": "export { quote }",
    "as_the_default": "export default quote",
}


@pytest.mark.parametrize("name", EXPORTED)
def test_a_line_that_exports_a_function_names_it(tmp_path: Path, name: str) -> None:
    """Without the function that line would name nothing."""
    files = {
        "package.json": '{"name": "shop"}\n',
        "src/quote.ts": f"function quote() {{ return 1 }}\nfunction publicQuote() {{ return 2 }}\n{EXPORTED[name]}\n",
    }
    assert _dead(tmp_path, files) == {"publicQuote": "confirmed"}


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
    assert _dead(tmp_path, files) == {"spare": "confirmed", "lonely": "confirmed"}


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
    return names_read(tree, TSX_LANGUAGE, source, own), time.process_time() - start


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


def test_an_update_reads_the_names_of_a_changed_file(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name": "shop"}\n')
    repo.write("src/quote.ts", "export const quotes = { quote() { return 1 } }\nexport function spare() { return 2 }\n")
    repo.write("src/user.ts", "import { quotes } from './quote'\nconsole.log(quotes)\n")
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
            cli, ["build", "--repo", str(repo.path), "--db", str(tmp_path / "out" / "graph.db"), *(["--incremental"] if text else [])]
        )
        assert done.exit_code == 0, done.output
        nodes = load(tmp_path / "out" / "graph.db").iter_nodes()
        said.append(next((n.metadata or {})["dead_status"] for n in nodes if n.name == "spare"))
    assert said == ["dead", "alive", "dead"]


def test_an_update_knows_the_new_name_of_a_default_export(tmp_path: Path) -> None:
    """Only the file that exports changes; the one that imports it stays as it was."""
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name": "shop"}\n')
    repo.write("src/use.ts", "import Home from './x'\nconsole.log([Home])\n")
    for name, more in (("First", ""), ("Second", "--incremental")):
        repo.write("src/x.ts", f"export default function {name}() {{\n  return 1\n}}\n")
        repo.commit(name)
        done = CliRunner().invoke(
            cli, ["build", "--repo", str(repo.path), "--db", str(tmp_path / "out" / "graph.db"), *filter(None, [more])]
        )
        assert done.exit_code == 0, done.output
        nodes = load(tmp_path / "out" / "graph.db").iter_nodes()
        assert {n.name: (n.metadata or {})["dead_status"] for n in nodes if n.kind == NodeKind.FUNCTION} == {name: "alive"}

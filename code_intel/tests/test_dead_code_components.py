"""`code-intel dead` answers for React components and hooks as it does for functions."""

import json
from contextlib import closing
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.cli_graph.commands import dead
from code_intel.constants import EdgeType
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.dead_code import KINDS, format_dead_code
from code_intel.tests.differential import Repo, build, load
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_typescript")


def _card(name: str, default: str = "") -> str:
    return f"export {default}function {name}() {{\n  return <i />\n}}\n"


USES = {
    "a tag": ("import { Card } from './card'\nexport default function Page() {\n  return <Card />\n}\n", "Card"),
    "lazy": ("import { lazy } from 'react'\nconst Late = lazy(() => import('./late'))\nexport default () => <Late />\n", "Late"),
    "dynamic": (
        "import dynamic from 'next/dynamic'\nconst L = dynamic(() => import('./card').then((m) => m.Card))\nexport default () => <L />\n",
        "Card",
    ),
    "handed on": ("import { Card } from './card'\nexport default () => <a as={Card} />\n", "Card"),
    "memo": ("import { memo } from 'react'\nimport { Card } from './card'\nexport default memo(Card)\n", "Card"),
    "a member": ("import { Menu } from './menu'\nexport default () => <Menu.Item />\n", "MenuItem"),
    "a hook": ("import { useCart } from './hooks'\nexport default () => <i>{useCart()}</i>\n", "useCart"),
}
FILES = {
    "package.json": json.dumps({"name": "shop", "private": True, "dependencies": {"react": "19", "next": "15"}}) + "\n",
    "tsconfig.json": '{"compilerOptions": {"jsx": "preserve", "baseUrl": ".", "paths": {"@/*": ["./app/*"]}}}\n',
    "app/card.tsx": _card("Card"),
    "app/late.tsx": _card("Late", "default "),
    "app/menu.tsx": "function MenuItem() {\n  return <i />\n}\nexport const Menu = { Item: MenuItem }\n",
    "app/hooks.ts": "import { useState } from 'react'\nexport function useCart() {\n  return useState(0)[0]\n}\n",
}


def _imported(*files: str) -> dict[str, str]:
    """Another name of each file is in use: only then the code itself says that the file is loaded, and what nobody takes of it is dead."""
    lines = [f"import {{ kept as kept{n} }} from '../{file.rpartition('.')[0]}'\nconsole.log(kept{n})\n" for n, file in enumerate(files)]
    return {"src/kept.ts": "".join(lines)}


KEPT = "export const kept = 1\n"
UNUSED = {
    "app/old.tsx": KEPT + _card("OldCard") + "OldCard.displayName = 'Card'\n",
    "app/list.tsx": KEPT + "function OldRow() {\n  return <i />\n}\nexport function OldList() {\n  return <OldRow />\n}\n",
    "app/old-hooks.ts": KEPT + "import { useState } from 'react'\nexport function useOld() {\n  return useState(1)\n}\n",
    **_imported("app/old.tsx", "app/list.tsx", "app/old-hooks.ts"),
}
CARD = {"app/card.tsx": KEPT + _card("Card"), **_imported("app/card.tsx")}  # and nobody takes the card


def _listed(root: Path, files: dict[str, str], *arguments: str) -> dict[str, list[str]]:
    """What the command says: tier -> names."""
    repo, db = Repo(root / "repo"), str(root / "out" / "graph.db")
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    for command in (["build"], ["dead", "--json", *arguments]):
        said = CliRunner().invoke(cli, [*command, "--repo", str(repo.path), "--db", db])
        assert said.exit_code == 0, said.output
    told = json.loads(said.stdout)
    return {tier: sorted(row["name"] for row in told[tier]) for tier in ("confirmed", "unreachable")}


@pytest.mark.parametrize(("page", "used"), USES.values(), ids=USES)
def test_a_component_in_use_is_not_listed_and_the_others_are(tmp_path: Path, page: str, used: str) -> None:
    said = _listed(tmp_path, {**FILES, **UNUSED, "app/page.tsx": page})
    assert used not in said["confirmed"] + said["unreachable"]
    assert {"OldCard", "OldList", "useOld"} <= {*said["confirmed"]} and said["unreachable"] == ["OldRow"]


def test_the_command_knows_every_kind_of_the_answer() -> None:
    kind = next(option for option in dead.params if option.name == "kind")
    assert isinstance(kind.type, click.Choice) and list(kind.type.choices) == list(KINDS)


def test_the_kinds_can_be_asked_for(tmp_path: Path) -> None:
    files = {**FILES, **UNUSED, "app/spare.ts": "export function spare() {\n  return 1\n}\n"}
    said = _listed(tmp_path, files, "--kind", "component")
    assert "OldCard" in said["confirmed"] and not {"useOld", "spare"} & {*said["confirmed"]}


PAGES = {
    "beside it": ("docs/a.mdx", "import { Card } from '../app/card'\n\n# One\n\n<Card />\n"),
    "by an alias": ("docs/a.mdx", "# One\n\nimport { Card } from '@/card'\n\n<Card />\n"),
    "through a barrel": ("docs/a.mdx", "import { Card } from '../app/ui'\n\n<Card />\n"),
    "over several lines, as a whole": ("docs/a.mdx", "import * as ui\n  from '../app/card'\n\n<ui.Card />\n"),
    "a page of Docusaurus": ("site/docs/a.md", "import { Card } from '@site/../app/card'\n\n<Card />\n"),
}
PAGES["a page of Astro"] = ("site/a.astro", "---\nimport { Card } from '../app/card'\nconst title = 'One'\n---\n<Card client:load />\n")
#: How frameworks have it in their own documentation, each a file that no code imports: (file, the names that are called, what it holds)
_LOAD = "export async function {}() {{\n  return 1\n}}\n"
NOT_IMPORTED = {
    "a page": ("app/routes/cart.tsx", "Page, ErrorBoundary", _card("Page", "default ") + _card("ErrorBoundary")),
    "in a line of its own": ("app/routes/cart.tsx", "ErrorBoundary", _card("Page") + _card("ErrorBoundary") + "export default Page\n"),
    "a default without a name": ("app/cart.tsx", "loader", "export const loader = () => 1\nexport default () => <p />\n"),
    "beside the package.json": ("browser.js", "wrapRootElement", "export const wrapRootElement = () => <p />\n"),
    "a page of Nuxt": ("pages/index.vue", "index", "<template><p /></template>\n"),
    "a page of SvelteKit": ("src/routes/+page.svelte", "+page", "<p>one</p>\n"),
    "what SvelteKit loads": ("src/routes/+page.server.ts", "load, prerender", _LOAD.format("load") + "export const prerender = false\n"),
    "a route of Astro": ("src/pages/api.json.ts", "GET", _LOAD.format("GET")),
    "a route without a page": ("app/routes/logout.tsx", "action", _LOAD.format("action")),
    "a page of Vike": ("pages/index/+Page.tsx", "Page", "export { Page }\n" + "function Page() {\n  return <i />\n}\n"),
    "what Nuxt imports by itself": ("composables/useCart.ts", "useTotal", "export function useTotal() {\n  return 1\n}\n"),
    "a forgotten file": ("src/old/cart.ts", "total, tax", _LOAD.format("total") + _LOAD.format("tax")),
}
#: The same of a file that is imported, or that passes on what another one has
OFFERED = {
    "a barrel of a barrel": ("app/index.ts", "Card", "export * from './ui'\n"),
    "a root of which a route takes the loader": (
        "app/root.tsx",
        "Layout, ErrorBoundary, App",
        _card("App", "default ") + _card("Layout") + _card("ErrorBoundary") + _LOAD.format("loader"),
    ),
}
#: What a page that is no source file says of the card -> its status
NAMED = {
    "its name in the text": ("docs/a.mdx", "# Card\n\nThe <Card /> of the shop.\n", "suspected"),
    "in Vue": ("app/a.vue", "<template><Card /></template>\n", "suspected"),
    "in Svelte": ("app/a.svelte", "<script>import { Card } from './card'</script>\n", "alive"),
    "in a script of HTML": ("a.html", "<script type=module>import { Card } from './app/card.js'</script>\n", "suspected"),
    "in a handler of HTML": ("a.html", "<a onclick='Card()'>x</a>\n", "suspected"),
    "in the text of HTML": ("a.html", "<h1>Card</h1>\n", "dead"),
    "a longer name": ("app/a.vue", "<template><CardList /></template>\n", "dead"),
    "plain text without a site": ("notes/a.md", "import { Card } from '../app/card'\n", "dead"),
    "not in UTF-8": ("docs/a.mdx", b"import { Card } from '../app/card'\n\ncaf\xe9 <Card />\n", "alive"),
    "with a mark for its bytes": ("docs/a.mdx", b"\xef\xbb\xbfimport { Card } from '../app/card'\n\n<Card />\n", "alive"),
}
BARREL = {
    "app/ui.ts": "export * from './more'\n",
    "app/more.ts": "export * from './card'\n",
    "site/docusaurus.config.js": "module.exports = {}\n",
}


def _card_is(root: Path, page: tuple[str, str], more: dict[str, str]) -> str:
    graph = build_graph(root, {**FILES, **more, page[0]: page[1]})
    card = next(n for n in graph.iter_nodes() if n.id == "app/card.tsx:Card:Component")
    return (card.metadata or {})["dead_status"]


@pytest.mark.parametrize("page", PAGES.values(), ids=PAGES)
def test_what_a_page_of_mdx_imports_is_in_use(tmp_path: Path, page: tuple[str, str]) -> None:
    assert _card_is(tmp_path, page, BARREL) == "alive"


@pytest.mark.parametrize(("page", "text", "status"), NAMED.values(), ids=NAMED)
def test_a_name_in_a_page_may_be_a_use(tmp_path: Path, page: str, text: str | bytes, status: str) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "out" / "graph.db"
    for path, content in {**FILES, **CARD}.items():
        repo.write(path, content)
    repo.write(page, "")
    (repo.path / page).write_bytes(text if isinstance(text, bytes) else text.encode())
    repo.commit("base")
    build(repo.path, db, incremental=False)
    card = load(db).get_node("app/card.tsx:Card:Component")
    assert card is not None and (card.metadata or {})["dead_status"] == status


def test_an_update_sees_a_page_come_and_go(tmp_path: Path) -> None:
    repo, db = Repo(tmp_path / "repo"), str(tmp_path / "out" / "graph.db")
    for path, text in {**FILES, **CARD}.items():
        repo.write(path, text)
    repo.commit("base")

    def is_dead(*mode: str) -> bool:
        for command in (["build", *mode], ["dead", "--json"]):
            said = CliRunner().invoke(cli, [*command, "--repo", str(repo.path), "--db", db])
            assert said.exit_code == 0, said.output
        return "Card" in {row["name"] for row in json.loads(said.stdout)["confirmed"]}

    assert is_dead()
    path, text = PAGES["beside it"]
    repo.write(path, text)
    repo.commit("a page")
    assert not is_dead("--incremental")
    repo.write(path, "# One\n")
    repo.commit("no use any more")
    assert is_dead("--incremental")


def _details(graph: KnowledgeGraph) -> dict[str, str | None]:
    kinds = ("Component", "Function", "Hook", "Constant")
    return {n.name: (n.metadata or {}).get("dead_detail") for n in graph.iter_nodes() if n.kind.value in kinds}


@pytest.mark.parametrize(("file", "names", "code"), NOT_IMPORTED.values(), ids=NOT_IMPORTED)
def test_what_a_file_exports_that_no_code_imports_may_be_in_use(tmp_path: Path, file: str, names: str, code: str) -> None:
    """No list of the places of frameworks: one that nobody here has heard of loads its files so, too."""
    details = _details(build_graph(tmp_path, {**FILES, file: code}))
    assert {details[name] for name in names.split(", ")} == {"file_not_imported"}, details


@pytest.mark.parametrize(("file", "names", "code"), OFFERED.values(), ids=OFFERED)
def test_what_a_file_offers_and_no_code_takes_may_be_in_use(tmp_path: Path, file: str, names: str, code: str) -> None:
    route = "import { loader } from '../root'\nexport const again = loader\n"
    details = _details(build_graph(tmp_path, {**FILES, **BARREL, "app/routes/a.ts": route, file: code} | ({} if "root" in file else CARD)))
    assert {details[name] for name in names.split(", ")} == {"offered"}, details


def test_the_answer_names_the_files_that_no_code_imports(tmp_path: Path) -> None:
    """A forgotten file is worth finding, and a route looks the same: the default answer says of both what is known, one row a file."""
    files = {
        "package.json": FILES["package.json"],
        "src/main.ts": "import { used } from './cart'\nused()\n",
        "src/cart.ts": "export function used() {\n  return 1\n}\nexport function spare() {\n  return 1\n}\n",
        "src/orphan.ts": _LOAD.format("total") + _LOAD.format("tax"),
        "src/orphan.test.ts": "import { tax } from './orphan'\ntax()\n",
        "src/routes/+page.ts": _LOAD.format("load"),
    }
    repo, db = Repo(tmp_path / "repo"), str(tmp_path / "out" / "graph.db")
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    runner, where = CliRunner(), ["--repo", str(repo.path), "--db", db]
    assert runner.invoke(cli, ["build", *where]).exit_code == 0
    told = json.loads(runner.invoke(cli, ["dead", "--json", *where]).stdout)
    assert [row["name"] for row in told["confirmed"]] == ["spare"]
    assert told["files_not_imported"] == [
        {"file_path": "src/orphan.ts", "exports": ["total"]},  # a test takes tax: that is said of it
        {"file_path": "src/routes/+page.ts", "exports": ["load"]},
    ]
    shown = runner.invoke(cli, ["dead", *where], env={"COLUMNS": "200"}).output
    with closing(GraphStore(Path(db))) as adapter:
        adapter.init_db()
        said = format_dead_code(adapter, None, "")
    assert isinstance(said, str)
    for text in (shown, said):
        assert (
            "2 files whose code no import in another TS, JS, Vue or Svelte file names, tests aside" in text
            and "may load them by their place" in text
        )
        assert text.count("orphan.ts") == text.count("+page.ts") == 1


@pytest.mark.parametrize(
    ("use", "detail"),
    [
        ("import Page from './page'\nconsole.log(Page)\n", "confirmed"),
        ("import type { loader } from './page'\nexport type Data = ReturnType<typeof loader>\n", "file_not_imported"),
        ("import { loader } from './page'\nconsole.log(loader)\n", "offered"),
    ],
)
def test_who_takes_the_default_of_a_file(tmp_path: Path, use: str, detail: str) -> None:
    page = _card("Page", "default ") + "export function loader() {\n  return 1\n}\nexport function spare() {\n  return 1\n}\n"
    graph = build_graph(tmp_path, {**FILES, "src/page.tsx": page, "src/use.ts": use})
    assert {n.name: (n.metadata or {}).get("dead_detail") for n in graph.iter_nodes()}["spare"] == detail


SAID = {  # a statement that sets a member -> what the code is that it stands behind, and whether that is in use
    "of a function": ("export const kept = 1\nexport function THING() {\n  return 1\n}\nTHING.label = 'x'\n", "confirmed"),
    "of a page's element": ("export const kept = 1\nconst THING = document.getElementById('x')\nTHING.textContent = 'ready'\n", None),
    "through a setter": (
        "export const kept = 1\nclass THING {\n  static set level(to: string) {\n    localStorage.level = to\n  }\n}\nTHING.level = 'x'\n",
        None,
    ),
}


@pytest.mark.parametrize(("code", "detail"), SAID.values(), ids=SAID)
def test_to_set_a_member_is_no_use_of_a_function_alone(tmp_path: Path, code: str, detail: str | None) -> None:
    graph = build_graph(tmp_path, {**FILES, "app/thing.ts": code, **_imported("app/thing.ts")})
    assert {n.name: (n.metadata or {}).get("dead_detail") for n in graph.iter_nodes()}["THING"] == detail


def test_an_element_that_another_script_of_the_page_sets(tmp_path: Path) -> None:
    files = {
        "index.html": "<p id=status></p><script src=dom.js></script><script src=app.js></script>\n",
        "dom.js": "const STATUS = document.getElementById('status')\n",
        "app.js": "STATUS.textContent = 'ready'\n",
    }
    graph = build_graph(tmp_path, {"package.json": '{"name": "shop"}\n', **files})
    assert {n.name: (n.metadata or {}).get("dead_status") for n in graph.iter_nodes()}["STATUS"] == "alive"


JOB = "export class MailJob {\n  perform() {\n    return 1\n  }\n  private spare() {\n    return 2\n  }\n}\n"


@pytest.mark.parametrize(
    ("more", "detail"),
    [
        ({}, "file_not_imported"),
        ({"src/index.ts": "export { MailJob } from './mail'\n"}, "offered"),
        (_imported("src/mail.ts"), "confirmed"),
    ],
)
def test_who_has_a_class_has_its_methods(tmp_path: Path, more: dict[str, str], detail: str) -> None:
    graph = build_graph(tmp_path, {"package.json": '{"name": "shop", "private": true}\n', "src/mail.ts": KEPT + JOB, **more})
    details = {n.name: (n.metadata or {}).get("dead_detail") for n in graph.iter_nodes()}
    assert (details["perform"], details["spare"]) == (detail, "confirmed")


CLASSES = {  # how a file that no import loads offers the class
    "at once": {"src/mail.ts": JOB},
    "by a line": {"src/mail.ts": JOB.removeprefix("export ") + "export { MailJob }\n"},
    "as the default": {"src/mail.ts": JOB.removeprefix("export ") + "export default MailJob\n"},
    "through another file": {"src/mail.ts": JOB, "src/index.ts": "export { MailJob } from './mail'\n"},
    "as the default of another file": {
        "src/mail.ts": JOB.replace("export ", "export default "),
        "src/index.ts": "export { default as Mail } from './mail'\n",
    },
    "as the default of another file, by a line": {
        "src/mail.ts": JOB.removeprefix("export ") + "export default MailJob\n",
        "src/index.ts": "export { default as Mail } from './mail'\n",
    },
    "as all that the file gives": {"src/mail.ts": JOB.removeprefix("export ") + "export = MailJob\n"},
    "as all that a script gives": {
        "jobs/mail.js": JOB.removeprefix("export ").replace("private spare", "#spare") + "module.exports = MailJob\n"
    },
    "in one that extends it": {"src/mail.ts": JOB.removeprefix("export ") + "export class LateJob extends MailJob {}\n"},
}


@pytest.mark.parametrize("files", CLASSES.values(), ids=CLASSES)
def test_the_methods_of_a_class_that_is_offered(tmp_path: Path, files: dict[str, str]) -> None:
    graph = build_graph(tmp_path, {"package.json": '{"name": "shop", "private": true}\n', **files})
    details = {n.name.lstrip("#"): (n.metadata or {}).get("dead_detail") for n in graph.iter_nodes()}
    assert details["perform"] in ("file_not_imported", "offered") and details["spare"] == "confirmed"


def test_a_method_whose_name_has_a_dot_belongs_to_its_class(tmp_path: Path) -> None:
    job = "export class MailJob {\n  [Symbol.dispose]() {\n    return 1\n  }\n}\n"
    graph = build_graph(tmp_path, {"package.json": '{"name": "shop", "private": true}\n', "src/mail.ts": job})
    assert not [n.id for n in graph.iter_nodes() if (n.metadata or {}).get("dead_detail") == "confirmed"]


@pytest.mark.parametrize("line", ["export default MailJob\n", "export { MailJob as default }\n"])
def test_a_star_passes_no_default_on(tmp_path: Path, line: str) -> None:
    mail = {"src/mail.ts": JOB.removeprefix("export ") + line, "src/index.ts": "export * from './mail'\n"}
    graph = build_graph(tmp_path, {**FILES, **mail, "src/use.ts": "import Mail from './mail'\nnew Mail()\n"})
    assert {n.name: (n.metadata or {}).get("dead_detail") for n in graph.iter_nodes()}["perform"] == "confirmed"


def test_a_star_passes_on_what_is_exported_by_its_name_too(tmp_path: Path) -> None:
    mail = {"src/mail.ts": JOB + "export default MailJob\n", "src/index.ts": "export * from './mail'\n"}
    graph = build_graph(tmp_path, {**FILES, **mail, "src/use.ts": "import Mail from './mail'\nnew Mail()\n"})
    assert {n.name: (n.metadata or {}).get("dead_detail") for n in graph.iter_nodes()}["perform"] == "offered"


@pytest.mark.parametrize("line", ["export default Home\n", "export { Home as default }\n"])
def test_a_page_that_passes_an_imported_component_on_uses_it(tmp_path: Path, line: str) -> None:
    home = "export default function HomeScreen() {\n  return <i />\n}\n"
    graph = build_graph(tmp_path, {**FILES, "src/home.tsx": home, "app/page.tsx": "import Home from '../src/home'\n" + line})
    screen = next(n for n in graph.iter_nodes() if n.name == "HomeScreen")
    assert (screen.metadata or {}).get("dead_status") == "alive"


PARTS = {
    "a component": ("export function Head() {\n  return <i />\n}\n" + _card("Card") + "Card.Head = Head\n", "Head"),
    "a constant": ("export const plain = { size: 1 }\n" + _card("Card") + "Card.defaultProps = plain\n", "plain"),
    "in a function": (
        "export const kit = { a: 1 }\nexport function Card() {\n  const made = function () {\n    return 1\n  }\n  made.tools = kit\n  return made\n}\n",
        "kit",
    ),
}


@pytest.mark.parametrize(("card", "part"), PARTS.values(), ids=PARTS)
def test_what_a_component_gets_as_a_member_is_used_there(tmp_path: Path, card: str, part: str) -> None:
    """The line uses nothing of the component, but it uses what stands on its right side: a test is not the only user of that."""
    files = {
        "app/card.tsx": card,
        "app/page.tsx": "import { Card } from './card'\nexport default () => <Card />\n",
        "app/card.test.tsx": f"import {{ {part} }} from './card'\ntest('it', () => {{\n  expect({part}).toBeTruthy()\n}})\n",
    }
    graph = build_graph(tmp_path, {**FILES, **files})
    assert [(n.metadata or {}).get("dead_status") for n in graph.iter_nodes() if n.name == part] == ["alive"]


@pytest.mark.parametrize(
    "own", ["import { name as me } from './card'\nconsole.log(me)\n", "import * as self from './card'\nconsole.log(self.name)\n"]
)
def test_a_file_that_imports_itself_is_imported_by_no_other(tmp_path: Path, own: str) -> None:
    card = own + "export const name = 1\nexport function old() {\n  return 1\n}\n"
    graph = build_graph(tmp_path, {"package.json": '{"name": "shop", "private": true}\n', "src/card.ts": card})
    marks = next(n.metadata or {} for n in graph.iter_nodes() if n.name == "old")
    assert marks["dead_reason"].startswith(
        "outside of tests no import of its code in another TypeScript, JavaScript, Vue or Svelte file names src/card.ts"
    )


def test_a_second_repository_with_a_folder_of_the_name_it_stands_under(tmp_path: Path) -> None:
    """The files of ``--frontend`` stand under ``frontend/``, and one of them may have such a folder of its own."""
    shop, web, db = Repo(tmp_path / "shop"), Repo(tmp_path / "web"), str(tmp_path / "out" / "graph.db")
    shop.write("shop/cart.py", "def total():\n    return 1\n")
    parts = "export default function {0}() {{\n  return 1\n}}\nexport const {0}_name = 1\nexport function {0}_old() {{\n  return 1\n}}\n"
    web.write("package.json", '{"name": "web", "private": true}\n')
    web.write("src/card.ts", parts.format("near"))
    web.write("frontend/src/card.ts", parts.format("far"))
    web.write("src/main.ts", "import near from './card'\nimport { far_name } from '../frontend/src/card'\nconsole.log(near, far_name)\n")
    for repo in (shop, web):
        repo.commit("base")
    where = ["--repo", str(shop.path), "--db", db]
    assert CliRunner().invoke(cli, ["build", *where, "--frontend", str(web.path)]).exit_code == 0
    details = _details(load(Path(db)))
    assert (details["near_old"], details["far_old"]) == ("confirmed", "offered")


BESIDE = {
    "code by another path": ("import { other } from './card'\nimport Tile from '@/card'\nconsole.log(other, Tile)\n", "confirmed", ""),
    "types by one path and code by another": (
        "import type { Kind } from './card'\nimport Tile from '@/card'\nexport const k: Kind = Tile\n",
        "confirmed",
        "",
    ),
    "all at once": (
        "import * as card from './card'\nconsole.log(card.other, card.default)\n",
        "offered",
        "takes all of app/card.tsx at once",
    ),
}


@pytest.mark.parametrize(("use", "detail", "said"), BESIDE.values(), ids=BESIDE)
def test_every_import_of_a_file_counts_however_it_is_written(tmp_path: Path, use: str, detail: str, said: str) -> None:
    """A file may import another one twice, by two texts that lead to it: what both take is taken."""
    card = "export default function Card() {\n  return <i />\n}\nexport const other = 1\nexport type Kind = unknown\nexport function old() {\n  return 1\n}\n"
    graph = build_graph(tmp_path, {**FILES, "app/card.tsx": card, "app/use.ts": use})
    marks = next(n.metadata or {} for n in graph.iter_nodes() if n.name == "old")
    assert marks["dead_detail"] == detail
    assert said in marks.get("dead_reason", "")


@pytest.mark.parametrize("line", ["export default Lost\n", "Lost.displayName = 'Lost'\nexport { Lost }\n"])
def test_a_line_that_uses_nothing_keeps_its_link(tmp_path: Path, line: str) -> None:
    """Who asks for the users of the component is told that line; dead code does not count it."""
    graph = build_graph(tmp_path, {**FILES, "app/lost.tsx": "const Lost = () => <i />\n" + line})
    lost = next(n for n in graph.iter_nodes() if n.name == "Lost")
    links = [e for e in graph.get_edges(edge_type=EdgeType.REFERENCES) if e.target_id == lost.id]
    assert [(e.source_id.split(":")[0], e.metadata["call_line"]) for e in links] == [("app/lost.tsx", 2)]
    assert (lost.metadata or {})["dead_detail"] == "file_not_imported"


@pytest.mark.parametrize(
    "card",
    [
        "class Lost {}\nexport default Lost\n",
        "const Lost = () => <i />\nexport default Lost\n",
        "function Lost() {\n  return <i />\n}\nexport default Lost\n",
        "const Lost = () => <i />\nexport { Lost as default }\n",
        "export default function Lost() {\n  return <i />\n}\n",
    ],
)
@pytest.mark.parametrize(
    "use", ["", "import It from './lost'\nexport const page = <It />\n", "export const page = lazy(() => import('./lost'))\n"]
)
def test_a_component_that_is_the_default_by_a_line_of_its_own(tmp_path: Path, card: str, use: str) -> None:
    more = {"app/lost.tsx": card} | ({"app/page.tsx": "import { lazy } from 'react'\n" + use} if use else {})
    graph = build_graph(tmp_path, {**FILES, **more})
    marks = next(n.metadata or {} for n in graph.iter_nodes() if n.name == "Lost")
    assert (marks["dead_status"], marks.get("dead_detail")) == (("alive", None) if use else ("suspected", "file_not_imported"))


def test_what_stands_beside_a_page_that_another_route_takes_by_its_name(tmp_path: Path) -> None:
    page = _card("CartPage") + _card("ErrorBoundary") + "export default CartPage\n"
    use = "import { CartPage } from './cart'\nexport default () => <CartPage />\n"
    graph = build_graph(tmp_path, {**FILES, "routes/cart.tsx": page, "routes/checkout.tsx": use})
    assert {n.name: (n.metadata or {}).get("dead_detail") for n in graph.iter_nodes()}["ErrorBoundary"] == "offered"


@pytest.mark.parametrize(
    "use",
    [
        {"src/use.ts": "import { session } from '$lib/session'\nsession()\n"},
        {"src/session.test.ts": "import { session } from './lib/session'\nsession()\n"},
        {"src/use.ts": "import type { session } from './lib/session'\nexport type Made = ReturnType<typeof session>\n"},
        {"src/use.ts": "const run = (await import(`./lib/${process.argv[2]}.ts`)).session\nrun()\nexport {}\n"},
        {"src/a.astro": "---\nimport { session } from './lib/session'\n---\n<p>{session()}</p>\n"},
    ],
)
def test_the_reason_says_no_more_than_the_imports_do(tmp_path: Path, use: dict[str, str]) -> None:
    """The file is imported, by an alias that only the bundler knows, a page, a test, for its types, or by a computed path:
    none of these names it for its code, as far as is known."""
    session = "export function session() {\n  return 1\n}\nexport function forget() {\n  return 1\n}\n"
    graph = build_graph(tmp_path, {"package.json": '{"name": "shop", "private": true}\n', "src/lib/session.ts": session, **use})
    marks = next(n.metadata or {} for n in graph.iter_nodes() if n.name == "forget")
    assert (
        marks["dead_reason"].startswith(
            "outside of tests no import of its code in another TypeScript, JavaScript, Vue or Svelte file names src/lib/session.ts, as far"
        )
        and marks["dead_status"] == "suspected"
    )


@pytest.mark.parametrize("taken", [False, True])
def test_the_entry_that_a_build_setting_names(tmp_path: Path, taken: bool) -> None:
    """umami publishes its components so, and takes one from the same file itself; its package.json names no entry."""
    files = {
        "package.json": json.dumps({"name": "shop", "dependencies": {"react": "19"}, "devDependencies": {"tsup": "8"}}),
        "src/index.ts": "export * from '../app/card'\nexport * from './more'\n",
        "src/more.ts": "export * from '../app/hooks'\n",
        "tsup.config.js": "import { defineConfig } from 'tsup'\nexport default defineConfig({ entry: { index: 'src/index.ts' } })\n",
        **({"src/main.ts": "import { useCart } from './index'\nuseCart()\n"} if taken else {}),
    }
    graph = build_graph(tmp_path, {**FILES, **files, "app/spare.tsx": _card("Spare")})
    marks = {n.name: (n.metadata or {}).get("dead_detail") for n in graph.iter_nodes()}
    assert (marks["Card"], marks["Spare"]) == ("perhaps_loaded", "file_not_imported")


@pytest.mark.parametrize("file", ["mdx-components.tsx", "src/mdx-components.tsx"])
def test_the_components_of_next_for_mdx(tmp_path: Path, file: str) -> None:
    graph = build_graph(tmp_path, {**FILES, file: "export function useMDXComponents(all: object) {\n  return all\n}\n"})
    assert {n.name: (n.metadata or {}).get("dead_status") for n in graph.iter_nodes()}["useMDXComponents"] == "alive"


def test_what_nobody_takes_of_a_file_that_is_imported_is_dead(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, {**FILES, **UNUSED})
    assert {n.name: (n.metadata or {}).get("dead_detail") for n in graph.iter_nodes()}["OldCard"] == "confirmed"

"""A definition whose path stands in a settings file is in use by whatever reads the settings; no code of the project names it."""

import itertools
import re
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo
from code_intel.tests.graph_fixture import build_graph
from pipeline import repo_files
from pipeline.frameworks import settings_paths

PY = "def main(*args):\n    return helper()\n\n\ndef helper():\n    return 1\n\n\ndef unused():\n    return 2\n\n\nclass Card:\n    def pay(self): ...\n"
TS = "export function main() {\n  return helper()\n}\n\nfunction helper() {\n  return 1\n}\n\nexport function unused() {\n  return 2\n}\n"
SAM = "Resources:\n  F:\n    Type: AWS::Serverless::Function\n    Properties:\n      CodeUri: ./orders/\n      Handler: api.main\n"


def _alive(graph: KnowledgeGraph) -> set[str]:
    facts = ((n.id.rpartition(":")[0], (n.metadata or {}).get("dead_status")) for n in graph.iter_nodes() if n.kind.value in _KINDS)
    return {name for name, status in facts if status == "alive"}


_KINDS = ("Function", "Method", "Class", "Constant")


@pytest.mark.parametrize(
    ("settings", "text", "code"),
    [
        ("pyproject.toml", "[tool.poe.tasks]\ndocs = { script = 'shop.cli:main' }\n", "shop/cli.py"),
        ("pyproject.toml", "[tool.poe.tasks]\ndocs.script = \"shop.cli:main(environ['X'])\"\n", "shop/cli.py"),
        ("services/pay/pyproject.toml", "[project.scripts]\npay = 'cli:main'\n", "services/pay/cli.py"),
        (
            "setup.py",
            "from setuptools import setup\nsetup(name='x', entry_points={'console_scripts': ['x = shop.cli:main']})\n",
            "shop/cli.py",
        ),
        ("setup.cfg", "[flake8:local-plugins]\nextension =\n  X1 = shop.cli:main\n", "shop/cli.py"),
        ("Dockerfile", 'FROM python:3.12\nCMD ["uvicorn", "shop.cli:main", "--factory"]\n', "shop/cli.py"),
        ("Procfile", "web: gunicorn 'shop.cli:main()'\n", "shop/cli.py"),
        ("langgraph.json", '{"graphs": {"agent": "./src/agent.py:main"}}\n', "src/agent.py"),
        ("langgraph.json", '{"graphs": {"agent": "./src/agent.ts:main"}}\n', "src/agent.ts"),
        ("logging.yaml", "formatters:\n  json:\n    (): shop.log.main\n", "shop/log.py"),
        ("serverless.yml", "functions:\n  a:\n    handler: src/api.main # the shop\n", "src/api.ts"),
        ("serverless.yml", "functions:\n  a: { handler: 'src/api.main' }\n", "src/api.py"),
        ("services/pay/serverless.yml", "functions:\n  a:\n    handler: ./api.main\n", "services/pay/api.js"),
        ("template.yaml", SAM, "orders/api.py"),
        ("template.yaml", SAM, "orders/api.ts"),
        ("logging.ini", "[formatter_json]\nclass=shop.log.main\n", "shop/log.py"),
        (".env", "HANDLER=shop.log.main\n", "shop/log.py"),
        ("logging.json", '{"class": "shop.log.main"}\n', "src/shop/log.py"),
        ("deploy/web.yaml", "command: [uvicorn, 'shop.web:main', --factory]\n", "services/api/shop/web.py"),
        ("infra/template.yaml", SAM.replace("./orders", "../orders"), "orders/api.py"),
        ("deploy/shop.service", "[Service]\nExecStart=/srv/bin/gunicorn shop.cli:main()\n", "shop/cli.py"),
        ("supervisord.conf", "[program:shop]\ncommand=gunicorn 'shop.cli:main()' ; the shop\n", "shop/cli.py"),
        (".flaskenv", "FLASK_APP=shop.cli:main\n", "shop/cli.py"),
        ("langgraph.json", '{"note": "see issue #4", "graphs": {"agent": "./src/agent.py:main"}}\n', "src/agent.py"),
        ("infra/main.tf", 'resource "aws_lambda_function" "a" {\n  handler = "orders/api.main"\n}\n', "orders/api.py"),
    ],
)
def test_what_settings_name_by_its_path_is_in_use(tmp_path: Path, settings: str, text: str, code: str) -> None:
    graph = build_graph(tmp_path, {settings: text, code: TS if code.endswith("s") else PY})
    assert _alive(graph) == {f"{code}:main", f"{code}:helper"}


OUT = '{"compilerOptions": {"outDir": "dist", "rootDir": "src"}}\n'


@pytest.mark.parametrize(
    "files",
    [
        {"serverless.yml": "functions:\n  a:\n    handler: dist/api.main\n", "tsconfig.json": OUT},
        {"serverless.yml": "functions:\n  a:\n    handler: ./build/api.main\n"},
        {"template.yaml": SAM.replace("./orders/", "dist/"), "tsconfig.json": OUT},
        {"template.yaml": SAM.replace("./orders/", "./dist"), "tsconfig.build.json": OUT, "package.json": "{}\n"},
    ],
    ids=["tsc", "a bundler", "a folder of its own", "another tsconfig"],
)
@pytest.mark.parametrize("folder", ["", "services/pay/"])
def test_a_path_to_a_compiled_file_means_its_source(tmp_path: Path, folder: str, files: dict[str, str]) -> None:
    graph = build_graph(
        tmp_path, {"package.json": "{}\n", f"{folder}src/api.ts": TS, **{folder + name: text for name, text in files.items()}}
    )
    assert _alive(graph) == {f"{folder}src/api.ts:main", f"{folder}src/api.ts:helper"}


@pytest.mark.parametrize(
    ("settings", "text"),
    [
        ("serverless.yml", "functions:\n  a:\n    handler: src/other.main\n"),
        ("serverless.yml", "# handler: orders/api.main\nfunctions: {}\n"),
        ("serverless.yml", "description: call orders/api.main for all\n"),
        ("locales/en.json", '{"orders/api.main": "Start"}\n'),
        ("template.yaml", SAM.replace("CodeUri: ./orders/", "CodeUri: ./carts/")),
        ("other/serverless.yml", "functions:\n  a:\n    handler: api.main\n"),
        ("settings.json", '{\n  // "handler": "orders/api.main"\n}\n'),
        ("main.tf", '/*\n  handler = "orders/api.main"\n*/\n'),
        ("app.ini", "[app]\n; factory = orders/api.main\n"),
        ("compose.yml", "services:\n  web:\n    image: orders/api:main\n"),
        ("tests/data/serverless.yml", "functions:\n  a:\n    handler: orders/api.main\n"),
    ],
    ids=[
        "another file",
        "a comment",
        "a sentence",
        "a key",
        "another folder",
        "beside another file",
        "a JSON comment",
        "a Terraform comment",
        "an INI comment",
        "an image",
        "a test's data",
    ],
)
def test_what_they_do_not_name_stays_dead(tmp_path: Path, settings: str, text: str) -> None:
    assert _alive(build_graph(tmp_path, {settings: text, "orders/api.py": PY})) == set()


def test_a_method_keeps_its_class_and_a_name_that_is_handed_on_its_definition(tmp_path: Path) -> None:
    settings = "[tool.shop]\npay = 'shop.cli:Card.pay'\n[tool.shop.more]\nrun = 'shop:begin'\n"
    graph = build_graph(tmp_path, {"pyproject.toml": settings, "shop/__init__.py": "from .cli import main as begin\n", "shop/cli.py": PY})
    assert _alive(graph) >= {"shop/cli.py:Card", "shop/cli.py:Card.pay", "shop/cli.py:main", "shop/cli.py:helper"}
    assert "shop/cli.py:unused" not in _alive(graph)


def test_a_class_that_settings_name_keeps_what_its_base_calls(tmp_path: Path) -> None:
    code = (
        "from setuptools import Command\n\n\nclass Generate(Command):\n    def run(self):\n        return parts()\n\n\ndef parts(): ...\n"
    )
    settings = "[tool.setuptools.cmdclass]\ngenerate = 'tools.commands.Generate'\n"
    graph = build_graph(tmp_path, {"pyproject.toml": settings, "tools/commands.py": code})
    assert _alive(graph) == {f"tools/commands.py:{name}" for name in ("Generate", "Generate.run", "parts")}


def test_two_languages_beside_each_other_are_both_looked_at(tmp_path: Path) -> None:
    text = "functions:\n  a:\n    handler: api.main\n  b:\n    handler: api.run\n"
    files = {"serverless.yml": text, "api.py": PY, "api.js": "export function run() {\n  return 1\n}\n"}
    assert _alive(build_graph(tmp_path, files)) == {"api.py:main", "api.py:helper", "api.js:run"}


def test_the_verdict_names_the_line(tmp_path: Path) -> None:
    text = "service: shop\n# the shop\nfunctions:\n  a:\n    handler: src/api.main\n"
    node = build_graph(tmp_path, {"serverless.yml": text, "src/api.py": PY}).get_node("src/api.py:main:Function")
    assert node is not None
    assert (node.metadata or {})["alive_reason"] == "alive_framework: settings: its path is in serverless.yml:5"


def test_a_settings_file_that_becomes_a_link_out_during_the_build_is_not_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret, listed, read, opened = tmp_path / "secret.json", repo_files.ending_with, Path.read_bytes, []
    secret.write_text('{"a": "./src/api.py:main"}\n')

    def swapped(root: Path, *endings: str) -> list[Path]:
        found = listed(root, *endings)
        for path in found:
            if path.name == "langgraph.json" and not path.is_symlink():
                path.unlink()
                path.symlink_to(secret)
        return found

    def noted(path: Path) -> bytes:
        opened.append(path.resolve())
        return read(path)

    monkeypatch.setattr(repo_files, "ending_with", swapped)
    monkeypatch.setattr(Path, "read_bytes", noted)
    repo = tmp_path / "repo"
    assert _alive(build_graph(tmp_path, {"langgraph.json": "{}\n", "other.json": "{}\n", "src/api.py": PY})) == set()
    assert (repo / "langgraph.json").is_symlink() and (repo / "other.json").resolve() in opened and secret.resolve() not in opened


def test_an_update_sees_the_path_come_and_go(tmp_path: Path) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "out" / "graph.db"

    def built(*mode: str) -> set[str]:
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *mode])
        assert result.exit_code == 0, result.output
        assert ("Incremental build complete" in result.output) == bool(mode), result.output
        return _alive(load_graph(db.parent))

    repo.write("src/api.py", PY)
    repo.write("langgraph.json", "{}\n")
    repo.commit("base")
    assert built() == set()
    for text, alive in (('{"graphs": {"a": "./src/api.py:main"}}\n', {"src/api.py:main", "src/api.py:helper"}), ("{}\n", set())):
        repo.write("langgraph.json", text)
        repo.commit("settings")
        assert built("--incremental") == alive


@pytest.mark.parametrize("before", ["", ": ", "= ", "- "])
def test_a_text_is_left_out_only_if_it_has_no_path(before: str) -> None:
    """Most settings files name no definition, so one sign is looked for before the whole form."""
    signs, found = ("a", ".", ":", "/", " ", '"', "#", "1", "\n"), 0
    for parts in itertools.product(signs, repeat=5):
        text = before + "".join(parts)
        all_of_them = [m.span() for form in (settings_paths._WITH_COLON, settings_paths._WITH_DOT) for m in form.finditer(text)]
        assert [m.span() for m in settings_paths._found(text)] == all_of_them, text
        found += bool(all_of_them)
    assert found > 500


def test_folder_questions_search_the_settings_text_once() -> None:
    searches = []

    def count(frame, event, arg):
        if event != "c_call" or not isinstance(getattr(arg, "__self__", None), re.Pattern):
            return
        if arg.__name__ == "search" and frame.f_locals.get("string") is text:
            searches.append(arg.__name__)
        if arg.__name__ == "finditer" and frame.f_code.co_name == "_folder_positions":
            searches.append(arg.__name__)

    before = sys.getprofile()
    for number in (12, 24):
        text = "\n".join(f"root: services/app{i}/src" for i in range(number))
        searches.clear()
        sys.setprofile(count)
        try:
            assert all(settings_paths._has_folder(text, f"services/app{i}/src") for i in range(number))
            assert not settings_paths._has_folder(text, "services/other/src")
        finally:
            sys.setprofile(before)
        assert len(searches) == 1


@pytest.mark.parametrize(
    ("text", "folder", "found"),
    [
        ("paths: (./services/café-web/src)", "services/café-web/src", True),
        ("paths: (/sub-services/café-web/src)", "services/café-web/src", False),
        ("paths: (./services/café-web/src_)", "services/café-web/src", False),
        ("paths: (__/)", "_/", False),
        ("paths: (`/_/`)", "/_/", True),
        ("paths: ./services/api-12/", "./services/api-12/", True),
    ],
)
def test_folder_index_uses_the_existing_word_boundaries(text: str, folder: str, found: bool) -> None:
    assert settings_paths._has_folder(text, folder) is found

"""Next.js 16 calls ``proxy.ts`` for the requests that its ``config`` selects, as it called ``middleware.ts`` before
(https://nextjs.org/docs/app/api-reference/file-conventions/proxy). A Dockerfile may bring the file to its place."""

import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.review.snapshot import build_graph
from code_intel.tests.differential import Repo, load
from pipeline.docker_copies import copied_places

APP = {
    "package.json": '{"name": "shop", "dependencies": {"next": "16.0.0"}}\n',
    "src/app/page.tsx": "export default function Page() {\n  return null\n}\n",
}
PROXY = """import { NextResponse } from 'next/server'

export const config = { matcher: '/about/:path*' }

function spare() {
  return 1
}

export function proxy(request: Request) {
  return NextResponse.next()
}
"""
DOCKER = "FROM node:22 AS deps\nWORKDIR /tmp\nFROM node:22 AS build\nWORKDIR /app\nCOPY --from=deps /tmp/node_modules ./node_modules\nCOPY . .\n{}\nRUN npm run build\n"

#: where the file lies -> the files, and whether Next.js finds it
PLACES = {
    "src": ({"src/proxy.ts": PROXY}, True),
    "src_default": ({"src/proxy.ts": PROXY.replace("export function proxy", "export default function guard")}, True),
    "src_middleware": ({"src/middleware.ts": PROXY.replace("function proxy", "function middleware")}, True),
    "elsewhere": ({"docker/proxy.ts": PROXY}, False),
    "below_src": ({"src/lib/proxy.ts": PROXY}, False),
    "copied_to_a_folder": ({"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("COPY docker/proxy.ts ./src")}, True),
    "copied_to_a_folder_with_a_slash": (
        {"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("COPY --chown=node:node docker/proxy.ts src/")},
        True,
    ),
    "copied_to_a_name": ({"docker/guard.ts": PROXY, "Dockerfile": DOCKER.format("COPY docker/guard.ts /app/src/proxy.ts")}, True),
    "copied_as_json": ({"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format('COPY ["docker/proxy.ts", "./src/"]')}, True),
    "copied_with_its_folder": ({"docker/over/proxy.ts": PROXY, "Dockerfile": DOCKER.format("COPY docker/over ./src")}, True),
    "copied_by_a_pattern": ({"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("COPY docker/*.ts \\\n  ./src/")}, True),
    "copied_by_a_pattern_for_its_folder": ({"docker/over/proxy.ts": PROXY, "Dockerfile": DOCKER.format("COPY docker/ov* ./src/")}, True),
    "copied_onto_a_file": ({"docker/a.ts": PROXY, "src/proxy.ts": "", "Dockerfile": DOCKER.format("COPY docker/a.ts src/proxy.ts")}, True),
    "copied_after_an_image_that_is_not_written_yet": (
        {"docker/proxy.ts": PROXY, "Dockerfile": "FROM --platform=linux/amd64\nWORKDIR /app\nCOPY . .\nCOPY docker/proxy.ts ./src\n"},
        True,
    ),
    "copied_after_instructions_that_are_not_written_yet": (
        {"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("ENV   \nARG  \nWORKDIR  \nCOPY  \nCOPY docker/proxy.ts ./src\nFROM  ")},
        True,
    ),
    "copied_after_an_image_by_a_variable": (
        {"docker/proxy.ts": PROXY, "Dockerfile": "FROM $BASE\nWORKDIR /app\nCOPY . .\nCOPY docker/proxy.ts ./src\n"},
        True,
    ),
    "copied_below_another_workdir": ({"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("WORKDIR src\nCOPY docker/proxy.ts .")}, True),
    "copied_in_a_stage_on_that_one": (
        {"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("FROM build AS last\nCOPY docker/proxy.ts ./src")},
        True,
    ),
    "copied_with_a_variable": (
        {"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("ARG WHERE=src\nCOPY docker/proxy.ts ./${WHERE}/")},
        True,
    ),
    "copied_with_a_variable_in_the_older_form": (
        {"docker/guard.ts": PROXY, "Dockerfile": DOCKER.format("ENV WHERE src\nCOPY docker/guard.ts /app/$WHERE/proxy.ts")},
        True,
    ),
    "copied_with_what_a_variable_is_otherwise": (
        {"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("ARG WHERE\nCOPY docker/proxy.ts ${WHERE:-./src}")},
        True,
    ),
    "copied_with_quotes": ({"docker/guard.ts": PROXY, "Dockerfile": DOCKER.format('COPY "docker/guard.ts" "/app/src/proxy.ts"')}, True),
    "copied_with_a_quote_that_is_not_closed": (
        {"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format('COPY "docker/proxy.ts ./src')},
        False,
    ),
    "copied_by_another_dockerfile": (
        {"docker/proxy.ts": PROXY, "docker/web.Dockerfile": DOCKER.format("COPY docker/proxy.ts ./src")},
        True,
    ),
    "copied_elsewhere": ({"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("COPY docker/proxy.ts /etc/proxy/")}, False),
    "copied_from_another_image": ({"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("COPY --from=deps docker/proxy.ts ./src")}, False),
    "a_comment": ({"docker/proxy.ts": PROXY, "Dockerfile": DOCKER.format("# COPY docker/proxy.ts ./src")}, False),
}


def _unused_in(graph: KnowledgeGraph) -> set[str]:
    """What is not in use for sure: an export of a file that no code imports is suspected, not dead."""
    judged = [n for n in graph.iter_nodes() if n.kind in (NodeKind.FUNCTION, NodeKind.CONSTANT)]
    return {n.name for n in judged if (n.metadata or {}).get("dead_status") != "alive"}


def _dead(tmp_path: Path, files: dict[str, str]) -> set[str]:
    repo = Repo(tmp_path / "repo")
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    return _unused_in(build_graph(repo.path, sorted(files)))


@pytest.mark.parametrize("name", PLACES)
def test_a_proxy_is_called_where_nextjs_finds_it(tmp_path: Path, name: str) -> None:
    files, called = PLACES[name]
    assert _dead(tmp_path, APP | files) == ({"spare"} if called else {"spare", "proxy", "config"})


def test_a_proxy_at_the_root(tmp_path: Path) -> None:
    app = {"package.json": APP["package.json"], "app/page.tsx": APP["src/app/page.tsx"]}
    assert _dead(tmp_path, app | {"proxy.ts": PROXY}) == {"spare"}


def test_many_dockerfiles_in_a_large_project_are_read_in_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every ``COPY`` that walks through all files takes seconds in each build and update of a monorepo."""
    files = [f"apps/a{i % 60}/src/f{i}.ts" for i in range(50_000)] + ["package.json", "package-lock.json"]
    for app in range(60):
        (tmp_path / f"apps/a{app}").mkdir(parents=True)
        copies = "COPY package*.json *.lock ./deps/\nCOPY apps/*/package.json ./all/\n" + "".join(
            f"COPY apps/a{app}/part{i} ./part{i}\n" for i in range(9)
        )
        (tmp_path / f"apps/a{app}/Dockerfile").write_text(
            f"FROM node\nWORKDIR /app\n{copies}COPY apps/a{app}/src/f{app}.ts ./src/proxy.ts\n"
        )
    monkeypatch.setattr("pipeline.docker_copies.tracked_files", lambda _: [*files, *(f"apps/a{app}/Dockerfile" for app in range(60))])
    start = time.process_time()
    places = copied_places(tmp_path)
    seconds = time.process_time() - start
    assert len(places) == 62 and "src/proxy.ts" in places["apps/a7/src/f7.ts"] and places["package-lock.json"] == {"deps/package-lock.json"}
    assert seconds < 1


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "Dockerfile.web", "docker/web.Dockerfile"])
def test_an_update_sees_a_new_dockerfile(tmp_path: Path, dockerfile: str) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in (APP | {"docker/proxy.ts": PROXY}).items():
        repo.write(path, text)
    said = []
    for more in ([], ["--incremental"]):
        if more:
            repo.write(dockerfile, DOCKER.format("COPY docker/proxy.ts ./src"))
        repo.commit("change")
        done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(tmp_path / "out" / "graph.db"), *more])
        assert done.exit_code == 0, done.output
        said.append(_unused_in(load(tmp_path / "out" / "graph.db")))
    assert said == [{"spare", "proxy", "config"}, {"spare"}]


def test_next_uses_the_copied_page_name_when_the_original_has_no_stem(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", APP["package.json"])
    repo.write("pages/.ts", "#!/usr/bin/env node\nexport function getServerSideProps() { return { props: {} } }\n")
    repo.write("Dockerfile", DOCKER.format("COPY pages/.ts ./pages/copied.ts"))
    repo.commit("copy the page")
    db = tmp_path / "out" / "graph.db"
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db)])
    assert done.exit_code == 0, done.output
    node = load(db).get_node("pages/.ts:getServerSideProps:Function")
    assert node is not None
    assert (node.metadata or {}).get("alive_reason") == "alive_framework: nextjs: getServerSideProps export of copied"

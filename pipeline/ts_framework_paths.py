"""What ``$lib/shop`` means in a SvelteKit project and ``~/shop`` in a Nuxt one, before the framework has written it down.

Both write a tsconfig with these ``paths`` when the project is started or built (``.svelte-kit/tsconfig.json``, ``.nuxt/tsconfig.json``), and
neither file is in git. So in a fresh clone nothing says them but the framework's own rules, which stand here. Where that file is there, it counts.

SvelteKit: ``$lib`` is ``kit.files.lib``, else ``lib`` in ``kit.files.src``, else ``src/lib``; from version 3 on only ``kit.alias`` is left
(https://svelte.dev/docs/kit/configuration, https://svelte.dev/docs/kit/migrating-to-sveltekit-3).
Nuxt: ``~`` and ``@`` are ``srcDir``, ``~~`` and ``@@`` the project, ``#shared`` and ``#server`` its folders of that name, and ``alias`` more of
them (https://nuxt.com/docs/4.x/api/nuxt-config). In a layer the first four are the layer's own
(https://nuxt.com/docs/4.x/guide/going-further/experimental-features#locallayeraliases).
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Collection
from typing import Any

import yaml
from tree_sitter import Node

from pipeline.repo_files import RepositoryFiles
from pipeline.ts_settings import ENDINGS, Settings, Unread, given_to, read_settings, tree_of

_NOT_MOVED = re.compile(r"spa-loading-template\.html|router\.options\b.*")  # what ``app/`` can hold in a project of the older layout
_OLD_LAYOUT = ("app.vue", "App.vue", "assets", "layouts", "middleware", "pages", "plugins")
_ONE_MAJOR = re.compile(r"[\^~=v]*(\d{1,9})(?:\.[\dx*]+)*(?:-[\w.]+)?\Z")  # ``^2.5.0``, ``~2.1``, ``2.x``


def project_of(repository: RepositoryFiles, home: str, folder: str) -> str:
    """The project of a folder in the package *home*: the nearest folder around it that has a configuration of its own, as a layer of Nuxt, else
    the package."""
    while folder != home and len(folder) > len(home):
        if any(
            repository.is_file(repository.root / folder / f"{name}.{ending}")
            for name in ("nuxt.config", "svelte.config")
            for ending in ENDINGS
        ):
            return folder
        folder = posixpath.dirname(folder)
    return home


def options_of(
    repository: RepositoryFiles, home: str, project: str, package: dict[str, Any], sources: Collection[str]
) -> dict[str, Any] | None:
    """The ``paths`` that a framework gives a project in the package of the folder *home*, as options of a tsconfig; None where it has none, or
    where the file that says them is there."""
    asks = frameworks_of(package)
    found: dict[str, str] = {}
    if "@sveltejs/kit" in asks and not _is_there(repository, project, ".svelte-kit/tsconfig.json"):
        found = _sveltekit(repository, project, _major(repository, home, "@sveltejs/kit", asks["@sveltejs/kit"]), sources)
    elif "nuxt" in asks and not any(
        _is_there(repository, at, f".nuxt/tsconfig{part}.json") for at in {home, project} for part in ("", ".app")
    ):
        found = _nuxt(repository, home, project, _major(repository, home, "nuxt", asks["nuxt"]), sources)
    paths = {name + star: [folder + star] for name, folder in found.items() for star in ("", "/*")}
    return {"paths": paths, "pathsBase": str(repository.root)} if paths else None


def frameworks_of(package: dict[str, Any]) -> dict[str, str]:
    """Those of the two that a package asks for, each with the versions."""
    fields = [held for field in ("dependencies", "devDependencies", "peerDependencies") if isinstance(held := package.get(field), dict)]
    return {name: held[name] for held in fields for name in ("@sveltejs/kit", "nuxt") if isinstance(held.get(name), str)}


def _is_there(repository: RepositoryFiles, home: str, name: str) -> bool:
    return repository.is_file(repository.root / home / name)


def _below(home: str, name: str) -> str:
    return posixpath.normpath(posixpath.join(home, name))


# -- the frameworks ------------------------------------------------------------------------------------------------
# Each gives the names with their folders in the repository. A name whose setting cannot be read is left out: it may stand for another folder.


def _sveltekit(repository: RepositoryFiles, home: str, major: int | None, sources: Collection[str]) -> dict[str, str]:
    kit = read_settings(repository, home, "svelte.config").inside("kit")
    kit = _given_to_sveltekit(repository, home) if kit.value is None else kit
    files = kit.inside("files")
    lib = files.path("lib")
    if lib is None:
        src = files.path("src")
        lib = f"{src or 'src'}/lib" if not isinstance(src, Unread) else src
    found: dict[str, str | Unread] = {}
    if major is None or major < 3:
        found["$lib"] = lib
        if isinstance(lib, str) and not any(f.startswith(_below(home, lib) + "/") for f in sources):
            del found["$lib"]
    return _in_the_repository(home, _with_alias(found, kit.inside("alias")))


def _given_to_sveltekit(repository: RepositoryFiles, home: str) -> Settings:
    """The object of ``sveltekit({...})`` in vite.config, where version 3 has its configuration."""
    tree = tree_of(repository, home, "vite.config")
    todo = [tree] if tree is not None else []
    while todo:
        node = todo.pop()
        if node.type == "call_expression" and _text(node.child_by_field_name("function")) == "sveltekit":
            arguments = node.child_by_field_name("arguments")
            given = next((a for a in arguments.named_children if a.type != "comment"), None) if arguments is not None else None
            return given_to(tree, given) if given is not None else Settings(tree, None)
        todo += node.named_children
    return Settings(tree, None)


_OF_A_LAYER = ("~", "@", "~~", "@@")


def _nuxt(repository: RepositoryFiles, home: str, project: str, major: int | None, sources: Collection[str]) -> dict[str, str]:
    config = read_settings(repository, project, "nuxt.config")
    own = _in_the_repository(project, _of_nuxt(config, project, major, sources))
    if project == home:
        return own
    around = read_settings(repository, home, "nuxt.config")
    if not _is_layer(around, home, project):
        return own
    main = _in_the_repository(home, _of_nuxt(around, home, major, sources))
    each_its_own = around.inside("experimental").get("localLayerAliases")
    if each_its_own is None or (not isinstance(each_its_own, Unread) and _text(each_its_own) == "true"):
        return {name: folder for name, folder in main.items() if name not in _OF_A_LAYER} | {n: own[n] for n in _OF_A_LAYER if n in own}
    is_off = not isinstance(each_its_own, Unread) and _text(each_its_own) == "false"
    return {name: folder for name, folder in main.items() if is_off or name not in _OF_A_LAYER}


def _is_layer(around: Settings, home: str, project: str) -> bool:
    """Nuxt takes each folder in ``layers/`` as a layer, and what ``extends`` names."""
    if posixpath.dirname(project) == _below(home, "layers"):
        return True
    extends = around.get("extends")
    each = extends.named_children if not isinstance(extends, Unread) and extends is not None and extends.type == "array" else [extends]
    return any(
        isinstance(path := around.path_of(one), str) and _below(home, path) == project for one in each if not isinstance(one, Unread)
    )


def _of_nuxt(config: Settings, home: str, major: int | None, sources: Collection[str]) -> dict[str, str | Unread]:
    asked = config.inside("future").get("compatibilityVersion") if major is not None and major <= 3 else None
    as_four = major is None or major > 3 or (not isinstance(asked, Unread) and _text(asked) == "4")
    src, server = config.path("srcDir"), config.path("serverDir")
    if src is None:
        src = asked if isinstance(asked, Unread) else "app" if as_four and _has_app(home, sources) else "."
    if server is None:
        server = asked if isinstance(asked, Unread) else "server" if as_four else f"{src}/server" if isinstance(src, str) else src
    found: dict[str, str | Unread] = {"~": src, "@": src, "~~": ".", "@@": ".", "#shared": "shared"}
    found["#server"] = server  # an older Nuxt does not know the name, nor does its code
    return _with_alias(found, config.inside("alias"))


def _with_alias(found: dict[str, str | Unread], alias: Settings) -> dict[str, str | Unread]:
    """The names with those that the project gives itself; one of these can begin with a name that is there: ``ui: "~/ui"``."""
    for name, value in alias.members():
        if name is None:  # more names, and any of these may be among them
            found = dict.fromkeys(found, Unread.IT)
            continue
        path = alias.path_of(value)
        first, slash, rest = path.partition("/") if isinstance(path, str) else ("", "", "")
        if first in found:
            given = found[first]
            path = given + slash + rest if isinstance(given, str) else given
        found[name.removesuffix("/*")] = path.removesuffix("/*") if isinstance(path, str) else path
    return found


def _in_the_repository(home: str, found: dict[str, str | Unread]) -> dict[str, str]:
    return {name: _below(home, path) for name, path in found.items() if isinstance(path, str)}


def _has_app(home: str, sources: Collection[str]) -> bool:
    """Whether the sources stand in ``app/``, by the rule of Nuxt 4: not if there is nothing in it but what has always been there, and
    the project beside it has the folders of the older layout."""
    start = f"{home}/" if home else ""
    inside = {f[len(start) :] for f in sources if f.startswith(start)}
    held = [f.removeprefix("app/") for f in inside if f.startswith("app/")]
    if any(not _NOT_MOVED.fullmatch(f) for f in held):
        return True
    return bool(held) and not any(f.split("/")[0] in _OLD_LAYOUT for f in inside)


def _text(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""


# -- which version ---------------------------------------------------------------------------------------------------


def _major(repository: RepositoryFiles, home: str, name: str, wanted: str) -> int | None:
    """The major version of a package that the project in *home* asks for: what its range says if that allows one alone, else what is
    installed by the lock file, else the lowest that the range names. None where nothing says it."""
    around = [home, *(posixpath.dirname(home[: m.end()]) for m in reversed(list(re.finditer("/", home)))), ""] if home else [""]
    if wanted.startswith("catalog:"):
        wanted = _from_catalog(repository, around, name, wanted.removeprefix("catalog:")) or wanted
    if (one := _ONE_MAJOR.fullmatch(wanted.rpartition("@")[2] if wanted.startswith("npm:") else wanted)) is not None:
        return int(one[1])
    version = next((v for folder in around if (v := _locked(repository, folder, home, name, wanted)) is not None), None)
    said = re.search(r"(?<!\d)\d{1,9}(?!\d)", version or ("" if ":" in wanted else wanted))
    return int(said[0]) if said is not None else None


def _from_catalog(repository: RepositoryFiles, around: list[str], name: str, catalog: str) -> str | None:
    """pnpm: the range that ``catalog:`` or ``catalog:old`` stands for (https://pnpm.io/catalogs)."""
    for folder in around:
        try:
            said = yaml.safe_load(repository.read_text(repository.root / folder / "pnpm-workspace.yaml"))
        except (OSError, yaml.YAMLError):
            continue
        said = said if isinstance(said, dict) else {}
        named = said.get("catalogs")
        held = said.get("catalog") if catalog in ("", "default") else named.get(catalog) if isinstance(named, dict) else None
        return held.get(name) if isinstance(held, dict) and isinstance(held.get(name), str) else None
    return None


def _locked(repository: RepositoryFiles, folder: str, home: str, name: str, wanted: str) -> str | None:
    """The version that the lock file in *folder* gives the project in *home*."""
    member, package = posixpath.relpath(home or ".", folder or "."), re.escape(name)
    for lock in ("pnpm-lock.yaml", "package-lock.json", "yarn.lock", "bun.lock"):
        try:
            text = repository.read_text(repository.root / folder / lock, errors="replace")
        except OSError:
            continue
        if lock == "package-lock.json":
            return _npm_locked(text, member, name)
        if lock == "pnpm-lock.yaml":  # read by its lines: such a file can have 50,000, and YAML takes seconds for them
            importer = re.search(rf"^  '?{re.escape(member)}'?:\n((?:    .*\n|\n)*)", text, re.MULTILINE)
            entry = rf"^ +'?{package}'?:(?: (\d\S*)|\n(?: {{8}}.*\n)*? {{8}}version: '?(\d[^\s('\"]*))"
            found = re.search(entry, importer[1] if importer is not None else text, re.MULTILINE)
            return (found[1] or found[2]) if found is not None else None
        entry = rf'"{package}": \["{package}@([^"]+)"'
        if lock == "yarn.lock":
            entry = rf'^(?:.*[ ,"])?{package}@(?:npm:)?{re.escape(wanted)}[",:].*\n\s+version:? "?([^"\n]+)'
        found = re.search(entry, text, re.MULTILINE)
        return found[1] if found is not None else None
    return None


def _npm_locked(text: str, member: str, name: str) -> str | None:
    try:
        packages = json.loads(text).get("packages")
    except (ValueError, AttributeError, RecursionError):
        return None
    folder = "" if member == "." else member
    while isinstance(packages, dict):
        entry = packages.get(f"{folder}/node_modules/{name}" if folder else f"node_modules/{name}")
        if isinstance(entry, dict) and isinstance(entry.get("version"), str):
            return entry["version"]
        if not folder:
            break
        folder = posixpath.dirname(folder)
    return None

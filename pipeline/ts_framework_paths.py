"""What ``$lib/shop`` means in a SvelteKit project and ``~/shop`` in a Nuxt one, before the framework has written it down.

Both write a tsconfig with these ``paths`` when the project is started or built (``.svelte-kit/tsconfig.json``, ``.nuxt/tsconfig.json``), and
neither file is in git. So in a fresh clone nothing says them but the framework's own rules, which stand here. Where that file is there, it counts.

SvelteKit: ``$lib`` is ``kit.files.lib``, else ``lib`` in ``kit.files.src``, else ``src/lib``; from version 3 on only ``kit.alias`` is left
(https://svelte.dev/docs/kit/configuration, https://svelte.dev/docs/kit/migrating-to-sveltekit-3).
Nuxt: ``~`` and ``@`` are ``srcDir``, ``~~`` and ``@@`` the project, ``#shared`` and ``#server`` its folders of that name, and ``alias`` more of
them (https://nuxt.com/docs/4.x/api/nuxt-config).
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import Any

import yaml
from tree_sitter import Node

from pipeline import repo_files
from pipeline.ts_parser import parse_file
from pipeline.ts_scopes import member_key

_ENDINGS = ("js", "ts", "mjs", "mts", "cjs")
_GIVES_BACK = frozenset({"as_expression", "satisfies_expression", "parenthesized_expression", "non_null_expression"})
_NOT_MOVED = re.compile(r"spa-loading-template\.html|router\.options\b.*")  # what ``app/`` can hold in a project of the older layout
_OLD_LAYOUT = ("app.vue", "App.vue", "assets", "layouts", "middleware", "pages", "plugins")
_ONE_MAJOR = re.compile(r"[\^~=v]*(\d+)(?:\.[\dx*]+)*(?:-[\w.]+)?\Z")  # ``^2.5.0``, ``~2.1``, ``2.x``


def options_of(root: Path, home: str, package: dict[str, Any], sources: Collection[str]) -> dict[str, Any] | None:
    """The ``paths`` that a framework gives the project in the folder *home*, as options of a tsconfig; None where it has none, or where the
    file that says them is there."""
    asks = {name: wanted for field in ("dependencies", "devDependencies", "peerDependencies") for name, wanted in _asked(package, field)}
    found: dict[str, str] = {}
    if "@sveltejs/kit" in asks and not _is_there(root, home, ".svelte-kit/tsconfig.json"):
        found = _sveltekit(root, home, _major(root, home, "@sveltejs/kit", asks["@sveltejs/kit"]), sources)
    elif "nuxt" in asks and not any(_is_there(root, home, f".nuxt/tsconfig{part}.json") for part in ("", ".app")):
        found = _nuxt(root, home, _major(root, home, "nuxt", asks["nuxt"]), sources)
    paths = {name + star: [folder + star] for name, folder in found.items() for star in ("", "/*")}
    return {"paths": paths, "pathsBase": str(root / home)} if paths else None


def _asked(package: dict[str, Any], field: str) -> Iterator[tuple[str, str]]:
    for name, wanted in (package.get(field) or {}).items() if isinstance(package.get(field), dict) else ():
        if isinstance(wanted, str):
            yield name, wanted


def _is_there(root: Path, home: str, name: str) -> bool:
    return repo_files.is_file(root, root / home / name)


def _below(home: str, name: str) -> str:
    return posixpath.normpath(posixpath.join(home, name))


# -- the frameworks ------------------------------------------------------------------------------------------------


def _sveltekit(root: Path, home: str, major: int | None, sources: Collection[str]) -> dict[str, str]:
    config = _config(root, home, "svelte.config")
    kit = _member(config, "kit") or _given_to_sveltekit(root, home)
    files = _member(kit, "files")
    lib = _path(_member(files, "lib")) or f"{_path(_member(files, 'src')) or 'src'}/lib"
    start = _below(home, lib) + "/"
    found = {"$lib": lib} if (major is None or major < 3) and any(f.startswith(start) for f in sources) else {}
    return found | {name.removesuffix("/*"): path.removesuffix("/*") for name, path in _texts(_member(kit, "alias"))}


def _given_to_sveltekit(root: Path, home: str) -> Node | None:
    """The object of ``sveltekit({...})`` in vite.config, where version 3 has its configuration."""
    tree = _tree(root, home, "vite.config")
    todo = [tree] if tree is not None else []
    while todo:
        node = todo.pop()
        if node.type == "call_expression" and _text(node.child_by_field_name("function")) == "sveltekit":
            return _object(tree, node)
        todo += node.named_children
    return None


def _nuxt(root: Path, home: str, major: int | None, sources: Collection[str]) -> dict[str, str]:
    config = _config(root, home, "nuxt.config")
    as_four = major is None or major > 3 or _text(_member(_member(config, "future"), "compatibilityVersion")) == "4"
    src = _path(_member(config, "srcDir")) or ("app" if as_four and _has_app(home, sources) else ".")
    server = _path(_member(config, "serverDir")) or ("server" if as_four else f"{src}/server")
    found = {"~": src, "@": src, "~~": ".", "@@": ".", "#shared": "shared"}
    found["#server"] = posixpath.normpath(server)  # an older Nuxt does not know the name, nor does its code
    for name, path in _texts(_member(config, "alias")):
        first, slash, rest = path.partition("/")
        found[name.removesuffix("/*")] = (found[first] + slash + rest if first in found else path).removesuffix("/*")
    return found


def _has_app(home: str, sources: Collection[str]) -> bool:
    """Whether the sources stand in ``app/``, by the rule of Nuxt 4: not if there is nothing in it but what has always been there, and
    the project beside it has the folders of the older layout."""
    start = f"{home}/" if home else ""
    inside = {f[len(start) :] for f in sources if f.startswith(start)}
    held = [f.removeprefix("app/") for f in inside if f.startswith("app/")]
    if any(not _NOT_MOVED.fullmatch(f) for f in held):
        return True
    return bool(held) and not any(f.split("/")[0] in _OLD_LAYOUT for f in inside)


# -- their configuration, as far as it is written as plain text ------------------------------------------------------


def _tree(root: Path, home: str, name: str) -> Node | None:
    for ending in _ENDINGS:
        path = root / home / f"{name}.{ending}"
        if repo_files.is_file(root, path):
            return parse_file(path.name, repo_files.read_text(root, path, errors="replace").encode()).tree.root_node
    return None


def _config(root: Path, home: str, name: str) -> Node | None:
    """The object that a configuration file exports."""
    tree = _tree(root, home, name)
    for statement in tree.named_children if tree is not None else ():
        if statement.type == "export_statement" and any(c.type == "default" for c in statement.children):
            return _object(tree, statement.child_by_field_name("value"))
        whole = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
        if whole is not None and whole.type == "assignment_expression" and _text(whole.child_by_field_name("left")) == "module.exports":
            return _object(tree, whole.child_by_field_name("right"))
    return None


def _object(tree: Node | None, value: Node | None) -> Node | None:
    """The object literal that a value is: itself, what ``defineNuxtConfig`` is given, or what a constant of the file holds."""
    for _ in range(8):
        if value is None or value.type == "object":
            return value
        if value.type in _GIVES_BACK:
            value = value.named_children[0]
        elif value.type == "call_expression":
            arguments = value.child_by_field_name("arguments")
            value = next((a for a in arguments.named_children if a.type != "comment"), None) if arguments is not None else None
        elif value.type == "identifier" and tree is not None:
            value = _constant(tree, _text(value))
        else:
            return None
    return None


def _constant(tree: Node, name: str) -> Node | None:
    for statement in tree.named_children:
        for declared in statement.named_children if statement.type in ("lexical_declaration", "variable_declaration") else ():
            if declared.type == "variable_declarator" and _text(declared.child_by_field_name("name")) == name:
                return declared.child_by_field_name("value")
    return None


def _member(obj: Node | None, name: str) -> Node | None:
    return dict(_members(obj)).get(name)


def _members(obj: Node | None) -> Iterator[tuple[str, Node]]:
    for pair in obj.named_children if obj is not None and obj.type == "object" else ():
        value = pair.child_by_field_name("value") if pair.type == "pair" else None
        if value is not None:
            key = pair.child_by_field_name("key")
            yield _plain(key) or member_key(key), value


def _texts(obj: Node | None) -> Iterator[tuple[str, str]]:
    for name, value in _members(obj):
        if (path := _path(value)) is not None:
            yield name, path


def _path(value: Node | None) -> str | None:
    """A path that is written as text, from the folder of the configuration, also as ``fileURLToPath(new URL("./x", import.meta.url))``."""
    while value is not None and value.type == "call_expression" and _text(value.child_by_field_name("function")) == "fileURLToPath":
        arguments = value.child_by_field_name("arguments")
        value = arguments.named_children[0] if arguments is not None and arguments.named_children else None
    if value is not None and value.type == "member_expression" and _text(value.child_by_field_name("property")) == "pathname":
        value = value.child_by_field_name("object")
    if value is not None and value.type == "new_expression" and _text(value.child_by_field_name("constructor")) == "URL":
        arguments = value.child_by_field_name("arguments")
        given = arguments.named_children if arguments is not None else []
        value = given[0] if len(given) == 2 and _text(given[1]) == "import.meta.url" else None
    path = _plain(value)
    return (
        posixpath.normpath(path) + ("/*" if path.endswith("/*") and not posixpath.normpath(path).endswith("/*") else "") if path else None
    )


def _plain(node: Node | None) -> str | None:
    if node is None or node.type not in ("string", "template_string") or any(c.type == "template_substitution" for c in node.children):
        return None
    return _text(node)[1:-1]


def _text(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""


# -- which version ---------------------------------------------------------------------------------------------------


def _major(root: Path, home: str, name: str, wanted: str) -> int | None:
    """The major version of a package that the project in *home* asks for: what its range says if that allows one alone, else what is
    installed by the lock file, else the lowest that the range names. None where nothing says it."""
    around = [home, *(posixpath.dirname(home[: m.end()]) for m in reversed(list(re.finditer("/", home)))), ""] if home else [""]
    if wanted.startswith("catalog:"):
        wanted = _from_catalog(root, around, name, wanted.removeprefix("catalog:")) or wanted
    if (one := _ONE_MAJOR.fullmatch(wanted.rpartition("@")[2] if wanted.startswith("npm:") else wanted)) is not None:
        return int(one[1])
    version = next((v for folder in around if (v := _locked(root, folder, home, name, wanted)) is not None), None)
    said = re.search(r"\d+", version or ("" if ":" in wanted else wanted))
    return int(said[0]) if said is not None else None


def _from_catalog(root: Path, around: list[str], name: str, catalog: str) -> str | None:
    """pnpm: the range that ``catalog:`` or ``catalog:old`` stands for (https://pnpm.io/catalogs)."""
    for folder in around:
        try:
            said = yaml.safe_load(repo_files.read_text(root, root / folder / "pnpm-workspace.yaml"))
        except (OSError, yaml.YAMLError):
            continue
        said = said if isinstance(said, dict) else {}
        named = said.get("catalogs")
        held = said.get("catalog") if catalog in ("", "default") else named.get(catalog) if isinstance(named, dict) else None
        return held.get(name) if isinstance(held, dict) and isinstance(held.get(name), str) else None
    return None


def _locked(root: Path, folder: str, home: str, name: str, wanted: str) -> str | None:
    """The version that the lock file in *folder* gives the project in *home*."""
    member, package = posixpath.relpath(home or ".", folder or "."), re.escape(name)
    for lock in ("pnpm-lock.yaml", "package-lock.json", "yarn.lock", "bun.lock"):
        try:
            text = repo_files.read_text(root, root / folder / lock, errors="replace")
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
    except (ValueError, AttributeError):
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

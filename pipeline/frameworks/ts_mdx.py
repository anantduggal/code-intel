"""MDX and Astro: what a page that is no source file imports from the project's code.

A ``.mdx`` file holds ``import`` and ``export`` lines beside its text (mdxjs.com, "What is MDX?", ESM): each begins at the start of a line
and goes on to the next empty one. Docusaurus reads its ``.md`` files so, too (docusaurus.io, "MDX and React"). An
``.astro`` file has its code between two lines ``---`` at its top (docs.astro.build, "Components"). Such a file is no source file of the graph, so nothing else says that it uses what it imports. An import counts by what it leads to, not by the name in the text.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path

from code_intel.constants import NodeKind
from pipeline import repo_files
from pipeline.frameworks.base import BaseFrameworkPlugin
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.tsindex import LANG, TsIndex, ts_index
from pipeline.ts_modules import ModuleResolver

_SETTINGS = "docusaurus.config."
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_ESM = re.compile(r"^(?:import|export)\b")


class MdxPlugin(BaseFrameworkPlugin):
    id = "mdx"
    display_name = "MDX and Astro"
    languages = frozenset({LANG})

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        idx = ts_index(ctx)
        sites = tuple(sorted({posixpath.dirname(f) for f in ctx.files(LANG) if posixpath.basename(f).startswith(_SETTINGS)}))
        roots: dict[str, str] = {}
        for mount, root in ctx.roots:
            modules = ModuleResolver(root, [f.removeprefix(mount) for f in ctx.files(LANG) if f.startswith(mount)])
            for page in _pages(mount, root, sites):
                text = _text(root, page.removeprefix(mount))
                code = _code_between_fences(text) if page.endswith(".astro") else _code(text)
                if not code:
                    continue
                ctx.file_cache.sources[page] = code.encode()  # all of the page that is code: the index reads it as it does any module
                for local, binding in idx.module(page).bindings.items():
                    target = _file_of(binding.module, page, mount, sites, modules)
                    if target is None:
                        continue
                    names = {binding.imported}
                    if binding.imported == "*":
                        names = set(re.findall(rf"\b{re.escape(local)}\.(\w+)", text)) or set(idx.module(target).named_exports)
                    for symbol in {s for name in names for s in _behind(idx, target, name, set())}:
                        roots.setdefault(symbol, f"alive_framework: mdx: is imported in {page}")
        return roots


def _text(root: Path, page: str) -> str:
    try:
        return repo_files.read_text(root, root / page, errors="replace").removeprefix("\ufeff")
    except OSError:  # gone since
        return ""


def _file_of(specifier: str, page: str, mount: str, sites: tuple[str, ...], modules: ModuleResolver) -> str | None:
    near = page.removeprefix(mount)
    if specifier.startswith("@site/"):  # the folder of the site (docusaurus.io, "Markdown links and imports")
        site = max((s for s in sites if not s or page.startswith(f"{s}/")), key=len, default=None)
        if site is None:
            return None
        specifier = posixpath.join(posixpath.relpath(site.removeprefix(mount) or ".", posixpath.dirname(near) or "."), specifier[6:])
        specifier = specifier if specifier.startswith(".") else f"./{specifier}"
    found = modules.resolve(specifier, near)
    return mount + found.path if found is not None else None


def _behind(idx: TsIndex, file: str, name: str, seen: set[tuple[str, str]]) -> Iterator[str]:
    """The symbols that an export of a file is, through every file that passes it on."""
    if (file, name) in seen:
        return
    seen.add((file, name))
    module = idx.module(file)
    local = module.default_export if name == "default" else module.named_exports.get(name)
    if local is not None and local in module.bindings:
        binding = module.bindings[local]
        target = idx.ctx.ts_module_file(binding.module, file)
        if target is not None:
            yield from _behind(idx, target, binding.imported, seen)
    elif local is not None and (symbol := idx.symbol(file, local)) is not None:
        yield symbol.id
    elif name == "default":  # `export default memo(Card)`, or one without a name
        yield from (n.id for n in idx.ctx.symbols_in({LANG}) if n.file_path == file and (n.metadata or {}).get("default_export"))
    elif local is None:
        for source in _passed_on_whole(idx, file):
            yield from _behind(idx, source, name, seen)


def _passed_on_whole(idx: TsIndex, file: str) -> Iterator[str]:
    """What stands behind each ``export * from`` of a file."""
    node = idx.ctx.graph.get_node(f"{file}:{posixpath.basename(file)}:{NodeKind.FILE}")
    for item in (node.metadata or {}).get("imports", ()) if node is not None else ():
        if item.get("reexport") and not item.get("specifiers") and (target := idx.ctx.ts_module_file(item["source"], file)) is not None:
            yield target


def _pages(mount: str, root: Path, sites: tuple[str, ...]) -> Iterator[str]:
    """The ``.mdx`` and ``.astro`` files, and the ``.md`` files of a Docusaurus site."""
    endings = (".mdx", ".astro", ".md") if sites else (".mdx", ".astro")
    repo_files.look_for(endings=endings)
    try:
        names = repo_files.all_files(root)
    except (OSError, subprocess.CalledProcessError):  # no repository
        return
    for page in (mount + name for name in names if name.endswith(endings)):
        if not page.endswith(".md") or any(not site or page.startswith(f"{site}/") for site in sites):
            yield page


def _code_between_fences(text: str) -> str:
    lines = text.splitlines()
    fences = [n for n, line in enumerate(lines) if line.strip() == "---"]
    return "\n".join(lines[fences[0] + 1 : fences[1]]) if len(fences) > 1 else ""


def _code(text: str) -> str:
    """The import and export lines of a page, without what stands in a block of code."""
    out: list[str] = []
    fence, inside = "", False
    for line in text.splitlines():
        mark = _FENCE.match(line)
        if fence:
            if mark is not None and mark[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif mark is not None and not inside:
            fence = mark[1]
        elif inside or _ESM.match(line):
            inside = bool(line.strip())
            out.append(line)
    return "\n".join(out)

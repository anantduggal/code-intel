"""Read tsconfig files: JSON with comments, and the options a file inherits through ``extends``."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from pipeline import repo_files
from pipeline.languages.of_file import suffix

logger = logging.getLogger(__name__)

_FOLDERS = ("outDir", "declarationDir", "rootDir", "baseUrl")
_FILE_LISTS = ("files", "include", "exclude")
_JAVASCRIPT = (".js", ".jsx", ".mjs", ".cjs")


def strip_jsonc(raw: str) -> str:
    """JSONC to JSON: drop ``//`` and ``/* */`` comments, then trailing commas, never inside a string (a
    ``"$schema": "https://..."`` line is not a comment)."""
    return _scan_jsonc(_scan_jsonc(raw, comments=True), comments=False)


def _scan_jsonc(raw: str, comments: bool) -> str:
    out: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if ch == '"':
            j = i + 1
            while j < n and raw[j] != '"':
                j += 2 if raw[j] == "\\" else 1
            out.append(raw[i : j + 1])
            i = j + 1
        elif comments and raw.startswith("//", i):
            j = raw.find("\n", i)
            i = n if j < 0 else j
        elif comments and raw.startswith("/*", i):
            j = raw.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif not comments and ch == ",":
            j = i + 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if not (j < n and raw[j] in "}]"):
                out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def read_tsconfig(root: Path, tsconfig_file: Path, depth: int = 0, *, repository: repo_files.RepositoryFiles | None = None) -> dict | None:
    """A tsconfig as a dict, with ``extends`` (relative paths, one or a list) merged under it: compilerOptions
    keys of the file win over its bases'."""
    repository = repository or repo_files.RepositoryFiles(root)
    try:
        raw = repository.read_text(tsconfig_file, errors="replace").removeprefix("\ufeff")
    except OSError:
        return None
    try:
        data = json.loads(strip_jsonc(raw))
    except json.JSONDecodeError:
        logger.warning("Failed to parse tsconfig at %s", tsconfig_file)
        return None
    if not isinstance(data, dict):
        return None
    options: dict = data["compilerOptions"] if isinstance(data.get("compilerOptions"), dict) else {}
    data["compilerOptions"] = options
    for key in _FOLDERS:
        if isinstance(options.get(key), str) and not options[key].startswith("${configDir}"):
            options[key] = str(tsconfig_file.parent / options[key])  # relative to the file that says it, also when inherited
    for key in _FILE_LISTS:
        if isinstance(data.get(key), list):
            data[key] = [p if str(p).startswith("${configDir}") else str(tsconfig_file.parent / str(p)) for p in data[key]]
    if "paths" in options:
        options["pathsBase"] = str(tsconfig_file.parent)  # where ``paths`` start when there is no baseUrl
    bases = data.get("extends")
    if bases and depth < 8:
        merged: dict = {}
        lists: dict = {}
        for base in [bases] if isinstance(bases, str) else list(bases):
            if not isinstance(base, str) or not base.startswith("."):
                continue  # a package (e.g. "@tsconfig/node18") is not read from node_modules
            parent = read_tsconfig(root, config_at(tsconfig_file.parent / base, repository=repository), depth + 1, repository=repository)
            if parent:
                merged.update(parent["compilerOptions"])
                lists.update({key: parent[key] for key in _FILE_LISTS if key in parent})
        merged.update(options)
        data = {**lists, **data, "compilerOptions": merged}
    return data


def config_at(path: Path, *, repository: repo_files.RepositoryFiles | None = None) -> Path:
    """The tsconfig that ``extends`` or a reference names: a folder's own, or the file, whose ``.json`` may be left out.
    Links are kept in the path: one may lead out of the repository."""
    path = Path(os.path.normpath(path))
    is_dir = repository.is_dir(path) if repository is not None else path.is_dir()
    if is_dir:
        return path / "tsconfig.json"
    return path if path.suffix else path.with_suffix(".json")


def source_layout(
    root: Path, config: str, sources: list[str], *, repository: repo_files.RepositoryFiles | None = None
) -> tuple[list[tuple[Path, Path]], Path | None]:
    """(output folder, the folder whose layout it repeats) pairs a project declares, and the folder its sources are in.

    Without ``rootDir``, TypeScript repeats the layout from the folder of the tsconfig since version 6, and from the common
    folder of the sources before; both are given, because a config does not say its version."""
    data = read_tsconfig(root, root / config, repository=repository) or {}
    home = (root / config).parent
    options = data.get("compilerOptions") or {}
    if isinstance(options.get("rootDir"), str):
        common = _resolved(options["rootDir"], home)
        repeated = [common]
    else:
        inputs = _inputs(root, home, data, sources)
        common = Path(os.path.commonpath([os.path.dirname(p) for p in inputs])) if inputs else None
        repeated = [home] if options.get("composite") or common in (None, home) else [common, home]
    outputs = [_resolved(options[key], home) for key in ("outDir", "declarationDir") if isinstance(options.get(key), str)]
    return [(out, folder) for out in outputs for folder in repeated], common


def _inputs(root: Path, home: Path, data: dict, sources: list[str]) -> list[str]:
    """The source files a project names in ``files``, or in ``include`` without ``exclude``."""
    options = data.get("compilerOptions") or {}
    named = {str(_resolved(f, home)) for f in _strings(data.get("files"))}
    include = _strings(data.get("include")) if "include" in data else [] if "files" in data else ["**/*"]
    patterns = [str(_resolved(p, home)) for p in include]
    chosen, starts = [_glob(p, hidden=False) for p in patterns], tuple(re.split(r"[*?]", p)[0] for p in patterns)
    # without ``exclude``, TypeScript leaves out the folders it writes to
    folders = [options[k] for k in ("outDir", "declarationDir") if isinstance(options.get(k), str)]
    left_out = [_glob(str(_resolved(p, home))) for p in (_strings(data["exclude"]) if "exclude" in data else folders)]
    javascript = options.get("allowJs", options.get("checkJs", False))
    # a program without an ending is none: TypeScript compiles files with one of its endings alone
    can_be = (f"{root}/{f}" for f in sources if suffix(f) and (javascript or not f.endswith(_JAVASCRIPT)))
    return [
        f
        for f in can_be
        if f in named or (f.startswith(starts) and any(p.fullmatch(f) for p in chosen) and not any(p.fullmatch(f) for p in left_out))
    ]


def _resolved(path: str, home: Path) -> Path:
    return Path(os.path.normpath(home / path.replace("${configDir}", str(home), 1)))


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _glob(pattern: str, hidden: bool = True) -> re.Pattern[str]:
    """A pattern of ``include`` or ``exclude``: ``*`` and ``?`` within a name, ``**/`` for any folders; a folder means all
    in it. In ``include`` a wildcard does not stand for a name that starts with a dot."""
    name = "[^/]" if hidden else r"(?:(?<!/)[^/]|[^/.])"
    parts = {"**/": f"(?:{name}[^/]*/)*", "**": f"(?:{name}[^/]*(?:/|$))*", "*": f"(?:{name}[^/]*)?", "?": name}
    body = "".join(parts.get(p) or re.escape(p) for p in re.split(r"(\*\*/|\*\*|\*|\?)", pattern))
    return re.compile(f"{body}(?:/(?:{name}[^/]*/)*{name}[^/]*)?")

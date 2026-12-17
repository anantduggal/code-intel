"""Find test files outside the call graph without walking an entire JS or TS checkout."""

import re
from collections.abc import Iterable, Iterator
from pathlib import Path

_EXT = re.compile(r"\.[cm]?[jt]sx?\Z")
_DIRS = ("__tests__", "tests", "test")


def _present(root: Path, path: Path) -> bool:
    try:
        return path.is_file() and path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False


def _package(root: Path, source: Path) -> Path | None:
    for parent in source.parents:
        if _present(root, parent / "package.json"):
            return parent
        if parent == root:
            break
    return None


def _matches(source: Path, package: Path | None) -> Iterator[Path]:
    folders = [source.parent]
    if package and source.parent != package and source.stem != "index":
        folders.append(package)
    for folder in folders:
        for group in _DIRS:
            for kind in ("test", "spec"):
                yield folder / group / source.with_suffix(f".{kind}{source.suffix}").name


def _declares_test(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return bool(re.search(rb"\b(?:describe|it|test)\s*\(", stream.read(8192)))
    except OSError:
        return False


def _entry(root: Path, package: Path) -> Iterator[Path]:
    for file in ("test.js", "test/test.js", "tests/test.js"):
        path = package / file
        if _present(root, path) and _declares_test(path):
            yield path


def _sources(roots: dict[str, Path], files: Iterable[str]) -> Iterator[tuple[str, Path, Path]]:
    for name in dict.fromkeys(files):
        if not _EXT.fullmatch(Path(name).suffix):
            continue
        prefix = max((p for p in roots if name.startswith(p)), key=len, default=None)
        if prefix is None:
            continue
        path = Path(name.removeprefix(prefix))
        if path.is_absolute() or ".." in path.parts:
            continue
        yield prefix, roots[prefix], roots[prefix] / path


def suite_hints(roots: dict[str, Path], files: Iterable[str], selected: set[str]) -> Iterator[tuple[str, str]]:
    """Prefer exact stems. Suggest a package entry only if nothing more specific is known."""
    seen = set(selected)
    packages: dict[tuple[str, Path, Path], None] = {}
    for prefix, root, source in _sources(roots, files):
        package = _package(root, source)
        if package:
            packages[prefix, root, package] = None
        for candidate in _matches(source, package):
            name = prefix + candidate.relative_to(root).as_posix()
            if name not in seen and _present(root, candidate):
                seen.add(name)
                yield name, "same filename in test directory"
    if not seen and len(packages) == 1:
        prefix, root, package = next(iter(packages))
        for candidate in _entry(root, package):
            yield prefix + candidate.relative_to(root).as_posix(), "package test entry only"

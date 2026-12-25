"""Which files of a project are its docs: written for people, and run by nothing."""

DOC_SUFFIXES = (".md", ".rst", ".txt", ".adoc")
_WITHOUT_A_SUFFIX = frozenset(
    {"README", "LICENSE", "LICENCE", "COPYING", "NOTICE", "AUTHORS", "CONTRIBUTORS", "CHANGELOG", "CHANGES", "HISTORY"}
)


def is_docs(path: str) -> bool:
    return path.endswith(DOC_SUFFIXES) or path.rpartition("/")[2] in _WITHOUT_A_SUFFIX

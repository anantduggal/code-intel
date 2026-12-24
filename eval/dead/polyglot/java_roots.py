"""Method liveness from Java's external entry points and method references (decision 0060)."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from tree_sitter import Node as SyntaxNode

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.languages.base import uses_are_resolved
from pipeline.languages.engine import Grammar, text
from pipeline.languages.java import SPEC, annotation_name
from pipeline.languages.java_calls import JavaIndex

# Position of the method name in the reflection or method-handle lookup.
_LOOKUP = {"getMethod": 0, "getDeclaredMethod": 0, "findVirtual": 1, "findStatic": 1, "findSpecial": 1, "bind": 1}
_PROTOCOLS = {"readObject", "readObjectNoData", "readResolve", "writeObject", "writeReplace", "serialVersionUID"}


def _service_classes(repo: Path, files: Iterable[str]) -> set[str]:
    names = set()
    for file in files:
        if "/META-INF/services/" not in "/" + file:
            continue
        path = repo / file
        if not path.is_file() or not path.resolve().is_relative_to(repo.resolve()):
            continue
        for line in path.read_text(errors="replace").splitlines():
            if name := line.partition("#")[0].strip():
                names.add(name.replace("$", "."))
    return names


def _literal_lookup(call: SyntaxNode, source: bytes) -> str | None:
    name = call.child_by_field_name("name")
    args = call.child_by_field_name("arguments")
    if name is None or args is None:
        return None
    position = _LOOKUP.get(text(name, source))
    if position is None:
        return None
    values = [child for child in args.named_children if child.type not in {"line_comment", "block_comment"}]
    if position >= len(values) or values[position].type != "string_literal":
        return None
    return text(values[position], source)[1:-1]


def _lookup_names(repo: Path, files: set[str], index: JavaIndex, mount: str) -> set[str]:
    # Inspect literals only in files with a reflection call. JavaIndex records argument types, not literal values.
    candidates = {site.path.removeprefix(mount) for site in index.sites if site.kind == "call" and site.name in _LOOKUP}
    grammar = Grammar(SPEC)
    names: set[str] = set()
    for file in candidates & files:
        path = repo / file
        if not path.is_file() or not path.resolve().is_relative_to(repo.resolve()):
            continue
        source = path.read_bytes()
        pending = [grammar.parse(source).root_node]
        while pending:
            node = pending.pop()
            if node.type == "method_invocation" and (name := _literal_lookup(node, source)):
                names.add(name)
            pending.extend(node.named_children)
    return names


def _references(index: JavaIndex) -> tuple[set[str], set[str]]:
    # A tied overload is insufficient evidence for a CALLS edge. Deleting any candidate is still unsafe.
    targets: set[str] = set()
    unresolved: set[str] = set()
    for site in index.sites:
        if site.kind != "ref":
            continue
        methods, _ = index.resolve_site(site)
        if methods:
            targets.update(method.node_id for method in methods)
        else:
            unresolved.add(site.name)
    return targets, unresolved


def _reason(method: Node, referenced: bool, services: set[str]) -> str | None:
    metadata = method.metadata or {}
    if method.is_test:
        return "alive_entry: Java test runner"
    if method.name == "main" and "static" in metadata.get("modifiers", ()):
        return "alive_entry: Java main"
    if _service_entry(method, services):
        return "alive_entry: ServiceLoader provider"
    if referenced:
        return "alive_reference: Java method reference or reflective lookup"
    if method.name in _PROTOCOLS or metadata.get("constructor"):
        return "alive_protocol: Java construction or serialization"
    return _contract(method)


def _service_entry(method: Node, services: set[str]) -> bool:
    owner = (method.qualified_name or "").partition("(")[0].rsplit(".", 1)[0].replace(":", ".")
    return owner in services and (bool((method.metadata or {}).get("constructor")) or method.name == "provider")


def _contract(method: Node) -> str | None:
    for decorator in method.decorators or ():
        name = annotation_name(decorator)
        if name in {
            "Override",
            "Bean",
            "Inject",
            "Autowired",
            "PostConstruct",
            "PreDestroy",
            "Scheduled",
            "EventListener",
            "Test",
            "ParameterizedTest",
        } or name.endswith("Mapping"):
            return f"alive_protocol: annotated method @{name}"
    if (method.metadata or {}).get("exported"):
        return "alive_public_api: public or protected Java member"
    return None


def apply_roots(graph: KnowledgeGraph, root: Path, files: Iterable[str], *, index: JavaIndex, mount: str = "") -> None:
    """Enable only methods parsed in this repository. Keep type and initializer safeguards intact."""
    tracked = set(files)
    services = _service_classes(root, tracked)
    targets, names = _references(index)
    names.update(_lookup_names(root, tracked, index, mount))
    for method in graph.iter_nodes():
        if method.kind != NodeKind.METHOD or method.file_path not in index.files:
            continue
        meta = method.metadata or {}
        if meta.get("language") != "java":
            continue
        meta.pop("dead_code_roots", None)
        meta.pop("dead_code_root", None)
        if reason := _reason(method, method.id in targets or method.name in names, services):
            meta["dead_code_root"] = reason
        method.metadata = meta
    uses_are_resolved(graph, index.files)  # calls by the tracer; method references and reflection above

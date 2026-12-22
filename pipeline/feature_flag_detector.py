"""Detect PostHog feature flags on FE (FeatureFlagSchemas) and BE (FlagExperiment enums).

Creates FeatureFlag nodes, SAME_FLAG edges for cross-repo linking,
and GATES edges from FeatureFlag nodes to consuming Components/Hooks/Functions.
"""

from __future__ import annotations

import bisect
import logging
import re
from pathlib import Path
from typing import Any

from tree_sitter import Language, Parser
from tree_sitter_typescript import language_tsx

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.scan import held, read_file

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# FE constants
# ---------------------------------------------------------------------------
_FE_FLAG_FILE = "packages/app/src/featureflags/useFeatureFlag.ts"

# ---------------------------------------------------------------------------
# BE constants
# ---------------------------------------------------------------------------
_BE_SCHEMA_FILE = "example/core/models/flags/flag_schema.py"

_BE_CLASS_RE = re.compile(r"^class\s+(Flag\w+)\s*\(", re.MULTILINE)
_BE_MEMBER_RE = re.compile(r"^\s+(\w+)\s*=\s*[\"']([^\"']+)[\"']", re.MULTILINE)

_CATEGORY_MAP: dict[str, str] = {
    "FlagExperiment": "experiment",
    "FlagPaymentExperiment": "payment",
    "FlagMobileExperiment": "mobile",
    "FlagBypasses": "bypass",
    "FlagPayload": "payload",
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def detect_feature_flags(
    graph: KnowledgeGraph,
    frontend_root: Path,
    be_repo_path: Path,
) -> KnowledgeGraph:
    """Main entry point. Called from cli.py after TS + Python import resolution.

    Extracts feature flags from both FE and BE, creates FeatureFlag nodes,
    links cross-repo flags with SAME_FLAG edges, and creates GATES edges
    from FeatureFlag nodes to the code that consumes them.
    """
    fe_flags = _extract_fe_flags(frontend_root)
    be_flags = _extract_be_flags(be_repo_path)
    fe_only, be_only, cross = _create_flag_nodes_and_edges(graph, fe_flags, be_flags)
    total = fe_only + be_only + cross
    logger.info("Created %d FeatureFlag nodes: %d cross-repo, %d FE-only, %d BE-only", total, cross, fe_only, be_only)

    # Detect GATES edges: FE call sites and BE FlagExperiment references
    fe_gates = _detect_fe_gates(graph, frontend_root, fe_flags)
    be_gates = _detect_be_gates(graph, be_repo_path, be_flags)
    logger.info("Created %d GATES edges: %d FE, %d BE", fe_gates + be_gates, fe_gates, be_gates)

    return graph


# ---------------------------------------------------------------------------
# Step 1: FE extraction
# ---------------------------------------------------------------------------


def _extract_fe_flags(frontend_root: Path) -> dict[str, dict[str, object]]:
    """Parse FeatureFlagSchemas from the FE TypeScript source.

    Returns mapping of flag_key -> {schema_type, possible_values}.
    """
    fe_path = frontend_root / _FE_FLAG_FILE
    source_bytes = read_file(frontend_root, _FE_FLAG_FILE) if held(frontend_root, [_FE_FLAG_FILE]) else None
    if source_bytes is None:
        logger.warning("FE flag file not found: %s", fe_path)
        return {}

    tsx_lang = Language(language_tsx())
    parser = Parser(tsx_lang)
    tree = parser.parse(source_bytes)

    # Find the FeatureFlagSchemas variable declaration
    schemas_object = _find_schemas_object(tree.root_node)
    if schemas_object is None:
        logger.warning("FeatureFlagSchemas declaration not found in %s", fe_path)
        return {}

    result: dict[str, dict[str, object]] = {}
    for child in schemas_object.children:
        if child.type != "pair":
            continue
        key_node = child.child_by_field_name("key")
        value_node = child.child_by_field_name("value")
        if key_node is None or value_node is None:
            continue

        # Extract key: property_identifier (unquoted) or string (quoted)
        key = _extract_key(key_node, source_bytes)
        if key is None:
            continue

        schema_type, possible_values = _classify_schema(value_node, source_bytes)
        result[key] = {"schema_type": schema_type, "possible_values": possible_values}

    return result


def _find_schemas_object(root_node: Any) -> Any | None:
    """Walk the AST to locate the FeatureFlagSchemas object literal."""
    for child in root_node.children:
        if child.type in ("lexical_declaration", "export_statement"):
            obj = _search_declaration(child)
            if obj is not None:
                return obj
    return None


def _search_declaration(node: Any) -> Any | None:
    """Recursively search for a variable_declarator named FeatureFlagSchemas."""
    for child in node.children:
        if child.type == "variable_declarator":
            name_node = child.child_by_field_name("name")
            if name_node is not None and name_node.text == b"FeatureFlagSchemas":
                value_node = child.child_by_field_name("value")
                return _unwrap_to_object(value_node)
        elif child.type == "lexical_declaration":
            result = _search_declaration(child)
            if result is not None:
                return result
    return None


def _unwrap_to_object(node: Any | None) -> Any | None:
    """Unwrap `as_expression` / `satisfies_expression` to get the inner object literal.

    Handles nested wrappers like `{ ... } as const satisfies Record<...>` where
    satisfies_expression wraps as_expression wraps object.
    """
    if node is None:
        return None
    if node.type == "object":
        return node
    # Recursively unwrap wrapper expressions
    if node.type in ("as_expression", "satisfies_expression"):
        for child in node.children:
            result = _unwrap_to_object(child)
            if result is not None:
                return result
    return None


def _extract_key(key_node: Any, source_bytes: bytes) -> str | None:
    """Extract the flag key string from an AST key node."""
    if key_node.type == "property_identifier":
        return key_node.text.decode("utf-8")
    if key_node.type == "string":
        raw = key_node.text.decode("utf-8")
        # Strip surrounding quotes (single or double)
        if len(raw) >= 2 and raw[0] in ("'", '"') and raw[-1] == raw[0]:
            return raw[1:-1]
    return None


def _classify_schema(value_node: Any, source_bytes: bytes) -> tuple[str, list[str]]:
    """Classify a schema value into (schema_type, possible_values)."""
    if value_node.type == "identifier":
        text = value_node.text.decode("utf-8")
        if text == "TOGGLE":
            return ("toggle", ["true", "false"])
        if text == "DEFAULT_VARIANTS":
            return ("variant", ["control", "test"])
        return ("unknown", [])
    if value_node.type == "call_expression":
        callee = value_node.child_by_field_name("function")
        if callee is not None and callee.text.decode("utf-8") == "ENUM":
            args_node = value_node.child_by_field_name("arguments")
            values: list[str] = []
            if args_node is not None:
                for arg in args_node.children:
                    if arg.type == "string":
                        raw = arg.text.decode("utf-8")
                        if len(raw) >= 2 and raw[0] in ("'", '"'):
                            values.append(raw[1:-1])
            return ("enum", values)
    return ("unknown", [])


# ---------------------------------------------------------------------------
# Step 2: BE extraction
# ---------------------------------------------------------------------------


def _extract_be_flags(be_repo_path: Path) -> dict[str, dict[str, str]]:
    """Parse FlagExperiment (and related) enums from the BE Python source.

    Returns mapping of flag_key -> {enum_name, enum_class, category}.
    """
    be_path = be_repo_path / _BE_SCHEMA_FILE
    source = read_file(be_repo_path, _BE_SCHEMA_FILE) if held(be_repo_path, [_BE_SCHEMA_FILE]) else None
    if source is None:
        logger.warning("BE schema file not found: %s", be_path)
        return {}

    text = source.decode("utf-8")

    # Find class boundaries
    class_spans: list[tuple[str, int]] = []
    for m in _BE_CLASS_RE.finditer(text):
        cls_name = m.group(1)
        if cls_name in _CATEGORY_MAP:
            class_spans.append((cls_name, m.start()))

    if not class_spans:
        logger.warning("No Flag enum classes found in %s", be_path)
        return {}

    result: dict[str, dict[str, str]] = {}

    for i, (cls_name, start) in enumerate(class_spans):
        # Class body extends from declaration start to next class start (or EOF)
        end = class_spans[i + 1][1] if i + 1 < len(class_spans) else len(text)
        class_body = text[start:end]

        for m in _BE_MEMBER_RE.finditer(class_body):
            member_name = m.group(1)
            # Skip dunder/private members
            if member_name.startswith("_"):
                continue
            flag_value = m.group(2)
            result[flag_value] = {
                "enum_name": member_name,
                "enum_class": cls_name,
                "category": _CATEGORY_MAP[cls_name],
            }

    return result


# ---------------------------------------------------------------------------
# Step 3: Create nodes and edges
# ---------------------------------------------------------------------------


def _create_flag_nodes_and_edges(
    graph: KnowledgeGraph,
    fe_flags: dict[str, dict[str, object]],
    be_flags: dict[str, dict[str, str]],
) -> tuple[int, int, int]:
    """Create FeatureFlag nodes and SAME_FLAG edges for cross-repo flags.

    Returns (fe_only_count, be_only_count, cross_count).
    """
    all_keys = set(fe_flags.keys()) | set(be_flags.keys())
    fe_only_count = 0
    be_only_count = 0
    cross_count = 0

    for key in sorted(all_keys):
        in_fe = key in fe_flags
        in_be = key in be_flags

        if in_fe and in_be:
            repo = "cross"
            cross_count += 1
        elif in_fe:
            repo = "fe"
            fe_only_count += 1
        else:
            repo = "be"
            be_only_count += 1

        # Build metadata
        metadata: dict[str, object] = {"repo": repo, "flag_key": key}

        if in_fe:
            fe_info = fe_flags[key]
            metadata["schema_type"] = fe_info["schema_type"]
            metadata["possible_values"] = fe_info["possible_values"]
        if in_be:
            be_info = be_flags[key]
            metadata["be_enum_name"] = be_info["enum_name"]
            metadata["be_enum_class"] = be_info["enum_class"]
            metadata["flag_category"] = be_info["category"]

        if in_fe and not in_be:
            metadata["be_missing"] = True
        if in_be and not in_fe:
            metadata["fe_missing"] = True

        node = Node(
            id=f"flag:{key}:FeatureFlag",
            name=key,
            kind=NodeKind.FEATURE_FLAG,
            file_path="",
            metadata=metadata,
        )
        graph.add_node(node)

        # SAME_FLAG edge for cross-repo flags
        if repo == "cross":
            be_info = be_flags[key]
            enum_class = be_info["enum_class"]
            # Look up the enum class node in the graph
            target_id = _find_enum_class_node_id(graph, enum_class)
            edge = Edge(
                source_id=node.id,
                target_id=target_id,
                type=EdgeType.SAME_FLAG,
                confidence=1.0,
                metadata={"flag_key": key},
            )
            graph.add_edge(edge)

    return fe_only_count, be_only_count, cross_count


def _find_enum_class_node_id(graph: KnowledgeGraph, enum_class: str) -> str:
    """Find the graph node ID for a BE enum class, or construct a best-effort ID."""
    # Search existing nodes for a matching class
    for node in graph.iter_nodes():
        if node.name == enum_class and node.kind == NodeKind.CLASS:
            return node.id
    # Best-effort fallback ID
    return f"{_BE_SCHEMA_FILE}:{enum_class}:Class"


# ---------------------------------------------------------------------------
# Step 4: FE GATES edge detection
# ---------------------------------------------------------------------------

_FE_FLAG_CALLERS = frozenset({"useFeatureFlag", "getFeatureFlag"})

# Regex to detect useFeatureFlag/getFeatureFlag calls in source text (for quick pre-filter)
_FE_FLAG_CALL_RE = re.compile(r"(?:useFeatureFlag|getFeatureFlag)\s*\(")


def _detect_fe_gates(
    graph: KnowledgeGraph,
    frontend_root: Path,
    fe_flags: dict[str, dict[str, object]],
) -> int:
    """Detect GATES edges from FeatureFlag nodes to FE Components/Hooks/Functions.

    Returns count of GATES edges created.
    """
    # Build lookup of frontend/ symbol nodes indexed by file_path
    symbol_lookup: dict[str, list[tuple[int, int, str]]] = {}
    for node in graph.iter_nodes():
        if not node.id.startswith("frontend/"):
            continue
        if node.is_test:  # a test that sets or reads a flag is not code the flag gates
            continue
        if node.kind not in (NodeKind.COMPONENT, NodeKind.HOOK, NodeKind.FUNCTION, NodeKind.METHOD):
            continue
        if node.start_line is None or node.end_line is None:
            continue
        fp = node.file_path
        if fp not in symbol_lookup:
            symbol_lookup[fp] = []
        symbol_lookup[fp].append((node.start_line, node.end_line, node.id))

    # Pre-sort each file's symbols by start_line for binary search
    for fp in symbol_lookup:
        symbol_lookup[fp].sort(key=lambda t: t[0])

    if not symbol_lookup:
        return 0

    tsx_lang = Language(language_tsx())
    parser = Parser(tsx_lang)

    gates_count = 0
    file_count = 0

    for file_path, symbols in symbol_lookup.items():
        # Resolve actual file on disk
        rel_path = file_path.removeprefix("frontend/")
        actual_path = frontend_root / rel_path
        if not actual_path.exists():
            continue

        source_bytes = actual_path.read_bytes()
        source_text = source_bytes.decode("utf-8", errors="replace")

        # Quick pre-filter: skip files with no flag calls
        if not _FE_FLAG_CALL_RE.search(source_text):
            continue

        tree = parser.parse(source_bytes)
        file_count += 1

        # Walk AST to find flag call sites
        gates_count += _walk_fe_flag_calls(graph, tree.root_node, source_bytes, file_path, symbols)

    logger.info("Detected %d FE GATES edges across %d files", gates_count, file_count)
    return gates_count


def _walk_fe_flag_calls(
    graph: KnowledgeGraph,
    root_node: Any,
    source_bytes: bytes,
    file_path: str,
    symbols: list[tuple[int, int, str]],
) -> int:
    """Walk tree-sitter AST finding useFeatureFlag/getFeatureFlag calls, create GATES edges."""
    count = 0
    # Stack-based AST traversal
    stack = [root_node]
    while stack:
        node = stack.pop()

        if node.type == "call_expression":
            result = _analyze_fe_flag_call(node, source_bytes, file_path, symbols)
            if result is not None:
                flag_key, gate_type, variant, enclosing_id, source_line, call_pattern = result
                flag_node_id = f"flag:{flag_key}:FeatureFlag"
                metadata: dict[str, Any] = {
                    "gate_type": gate_type,
                    "source_line": source_line,
                    "call_pattern": call_pattern,
                }
                if variant is not None:
                    metadata["variant"] = variant

                edge = Edge(
                    source_id=flag_node_id,
                    target_id=enclosing_id,
                    type=EdgeType.GATES,
                    confidence=1.0,
                    metadata=metadata,
                )
                graph.add_edge(edge)
                count += 1

        for child in node.children:
            stack.append(child)

    return count


def _analyze_fe_flag_call(
    call_node: Any,
    source_bytes: bytes,
    file_path: str,
    symbols: list[tuple[int, int, str]],
) -> tuple[str, str, str | None, str, int, str] | None:
    """Analyze a call_expression node for useFeatureFlag/getFeatureFlag patterns.

    Returns (flag_key, gate_type, variant, enclosing_node_id, source_line, call_pattern)
    or None if not a flag call or has dynamic key.
    """
    callee = call_node.child_by_field_name("function")
    if callee is None:
        return None

    callee_text = callee.text.decode("utf-8")

    # Check if it's a flag call: useFeatureFlag, getFeatureFlag, or posthog.getFeatureFlag
    if callee_text not in _FE_FLAG_CALLERS:
        # Check for posthog.getFeatureFlag (member_expression)
        if callee.type == "member_expression":
            prop = callee.child_by_field_name("property")
            if prop is not None and prop.text.decode("utf-8") == "getFeatureFlag":
                pass  # Continue processing
            else:
                return None
        else:
            return None

    # Extract the key argument
    args_node = call_node.child_by_field_name("arguments")
    if args_node is None or len(args_node.children) < 2:
        return None

    # First real argument (skip opening paren)
    first_arg = None
    for child in args_node.children:
        if child.type == "string":
            first_arg = child
            break

    if first_arg is None:
        # Dynamic key (variable, not string literal) -- skip gracefully
        return None

    raw_key = first_arg.text.decode("utf-8")
    if len(raw_key) >= 2 and raw_key[0] in ("'", '"') and raw_key[-1] == raw_key[0]:
        flag_key = raw_key[1:-1]
    else:
        return None

    source_line = call_node.start_point[0] + 1  # 1-indexed

    # Determine gate_type and call_pattern by analyzing context
    gate_type, variant, call_pattern = _classify_fe_gate(call_node, source_bytes)

    # Find enclosing symbol
    enclosing_id = _find_enclosing_symbol(source_line, symbols)
    if enclosing_id is None:
        return None

    return (flag_key, gate_type, variant, enclosing_id, source_line, call_pattern)


def _classify_fe_gate(
    call_node: Any,
    source_bytes: bytes,
) -> tuple[str, str | None, str]:
    """Classify the gate type based on how the flag call result is used.

    Returns (gate_type, variant, call_pattern).
    """
    parent = call_node.parent

    # Pattern 1: Inline chained - useFeatureFlag('key').enabled or useFeatureFlag('key').is('test')
    if parent is not None and parent.type == "member_expression":
        prop = parent.child_by_field_name("property")
        if prop is not None:
            prop_text = prop.text.decode("utf-8")
            if prop_text == "enabled":
                # Check for negation: !useFeatureFlag('key').enabled
                grandparent = parent.parent
                if grandparent is not None and grandparent.type == "unary_expression":
                    operator = grandparent.children[0] if grandparent.children else None
                    if operator is not None and operator.text == b"!":
                        return ("disabled", None, "inline")
                return ("enabled", None, "inline")
            if prop_text == "is":
                # .is('test') -> the parent.parent should be a call_expression
                gp = parent.parent
                if gp is not None and gp.type == "call_expression":
                    variant = _extract_first_string_arg(gp)
                    return ("variant", variant, "inline")
            if prop_text == "value":
                return ("value_check", None, "inline")
        return ("reference", None, "inline")

    # Pattern 2: Variable binding - const flag = useFeatureFlag('key')
    if parent is not None and parent.type == "variable_declarator":
        name_node = parent.child_by_field_name("name")
        if name_node is not None:
            if name_node.type == "object_pattern":
                # Destructured: const { enabled } = useFeatureFlag('key')
                return _classify_destructured(name_node)
            # Regular binding: const flag = useFeatureFlag('key')
            var_name = name_node.text.decode("utf-8")
            return _classify_bound_variable(parent, var_name, source_bytes)

    return ("reference", None, "inline")


def _classify_destructured(pattern_node: Any) -> tuple[str, str | None, str]:
    """Classify destructured pattern: const { enabled } = useFeatureFlag(...)."""
    for child in pattern_node.children:
        if child.type == "shorthand_property_identifier_pattern":
            text = child.text.decode("utf-8")
            if text == "enabled":
                return ("enabled", None, "destructured")
            if text == "value":
                return ("value_check", None, "destructured")
    return ("reference", None, "destructured")


def _classify_bound_variable(
    declarator_node: Any,
    var_name: str,
    source_bytes: bytes,
) -> tuple[str, str | None, str]:
    """Classify bound variable usage by scanning the enclosing function scope.

    Looks for property accesses on the variable: flag.enabled, flag.is('test'), etc.
    """
    # Walk up to find the enclosing function body
    enclosing_body = _find_enclosing_function_body(declarator_node)
    if enclosing_body is None:
        return ("reference", None, "binding")

    # Search for property accesses on the variable
    best_gate_type = "reference"
    best_variant: str | None = None

    stack = [enclosing_body]
    while stack:
        node = stack.pop()
        if node.type == "member_expression":
            obj = node.child_by_field_name("object")
            prop = node.child_by_field_name("property")
            if obj is not None and prop is not None and obj.text.decode("utf-8") == var_name:
                prop_text = prop.text.decode("utf-8")
                if prop_text == "enabled":
                    # Check for negation
                    parent = node.parent
                    if parent is not None and parent.type == "unary_expression":
                        operator = parent.children[0] if parent.children else None
                        if operator is not None and operator.text == b"!":
                            return ("disabled", None, "binding")
                    return ("enabled", None, "binding")
                if prop_text == "is":
                    gp = node.parent
                    if gp is not None and gp.type == "call_expression":
                        variant = _extract_first_string_arg(gp)
                        return ("variant", variant, "binding")
                if prop_text == "value":
                    best_gate_type = "value_check"
        for child in node.children:
            stack.append(child)

    return (best_gate_type, best_variant, "binding")


def _find_enclosing_function_body(node: Any) -> Any | None:
    """Walk up from a node to find the enclosing function's statement_block."""
    current = node.parent
    while current is not None:
        if current.type in ("function_declaration", "arrow_function", "method_definition"):
            body = current.child_by_field_name("body")
            return body
        current = current.parent
    return None


def _extract_first_string_arg(call_node: Any) -> str | None:
    """Extract the first string argument from a call_expression."""
    args = call_node.child_by_field_name("arguments")
    if args is None:
        return None
    for child in args.children:
        if child.type == "string":
            raw = child.text.decode("utf-8")
            if len(raw) >= 2 and raw[0] in ("'", '"'):
                return raw[1:-1]
    return None


def _find_enclosing_symbol(
    line: int,
    symbols: list[tuple[int, int, str]],
) -> str | None:
    """Find the symbol whose line range contains the given line.

    Uses binary search on sorted symbols for efficiency.
    """
    # Binary search: find rightmost symbol whose start_line <= line
    starts = [s[0] for s in symbols]
    idx = bisect.bisect_right(starts, line) - 1

    # Check from idx backwards for the best containing symbol
    while idx >= 0:
        start, end, node_id = symbols[idx]
        if start <= line <= end:
            return node_id
        idx -= 1

    return None


# ---------------------------------------------------------------------------
# Step 5: BE GATES edge detection
# ---------------------------------------------------------------------------

# Regex for FlagExperiment (and related enum) member references
_BE_ENUM_REF_RE = re.compile(
    r"(FlagExperiment|FlagMobileExperiment|FlagBypasses|FlagPayload|FlagPaymentExperiment)\.(\w+)"
)

# Regex for classifying BE gate type by surrounding method call
_BE_GATE_TYPE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("enabled", re.compile(r"is_experiment_enabled")),
    ("variant", re.compile(r"get_experiment_variant_key")),
    ("sdk_call", re.compile(r"get_feature_flag")),
]


def _detect_be_gates(
    graph: KnowledgeGraph,
    be_repo_path: Path,
    be_flags: dict[str, dict[str, str]],
) -> int:
    """Detect GATES edges from FeatureFlag nodes to BE Functions/Methods.

    Returns count of GATES edges created.
    """
    # Build inverse mapping: (enum_class, member_name) -> flag_key
    enum_member_to_key: dict[tuple[str, str], str] = {}
    for flag_key, info in be_flags.items():
        enum_member_to_key[(info["enum_class"], info["enum_name"])] = flag_key

    # Build BE symbol lookup by file_path
    be_symbols: dict[str, list[tuple[int, int, str]]] = {}
    for node in graph.iter_nodes():
        if node.id.startswith("frontend/"):
            continue
        if node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD):
            continue
        if node.start_line is None or node.end_line is None:
            continue
        fp = node.file_path
        if fp not in be_symbols:
            be_symbols[fp] = []
        be_symbols[fp].append((node.start_line, node.end_line, node.id))

    # Sort each file's symbols
    for fp in be_symbols:
        be_symbols[fp].sort(key=lambda t: t[0])

    if not be_symbols:
        return 0

    gates_count = 0
    func_count = 0

    for file_path, symbols in be_symbols.items():
        actual_path = be_repo_path / file_path
        if not actual_path.exists():
            continue

        try:
            file_text = actual_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        # Quick pre-filter: skip files without FlagExperiment references
        if "Flag" not in file_text:
            continue

        file_lines = file_text.splitlines()
        func_count_file = 0

        for start_line, end_line, node_id in symbols:
            # Extract the function's source lines (1-indexed, inclusive)
            func_lines = file_lines[start_line - 1 : end_line]
            func_text = "\n".join(func_lines)

            for match in _BE_ENUM_REF_RE.finditer(func_text):
                enum_class = match.group(1)
                member_name = match.group(2)

                # Skip _missing_ and other private members
                if member_name.startswith("_"):
                    continue

                flag_key = enum_member_to_key.get((enum_class, member_name))
                if flag_key is None:
                    continue

                # Classify gate type from surrounding context
                match_line = func_text[: match.start()].count("\n")
                context_start = max(0, match_line - 1)
                context_end = min(len(func_lines), match_line + 2)
                context = "\n".join(func_lines[context_start:context_end])

                gate_type = "reference"
                for gt, pattern in _BE_GATE_TYPE_PATTERNS:
                    if pattern.search(context):
                        gate_type = gt
                        break

                flag_node_id = f"flag:{flag_key}:FeatureFlag"
                source_line_abs = start_line + match_line

                edge = Edge(
                    source_id=flag_node_id,
                    target_id=node_id,
                    type=EdgeType.GATES,
                    confidence=1.0,
                    metadata={
                        "gate_type": gate_type,
                        "be_enum_class": enum_class,
                        "be_enum_member": member_name,
                        "source_line": source_line_abs,
                    },
                )
                graph.add_edge(edge)
                gates_count += 1
                func_count_file += 1

        if func_count_file > 0:
            func_count += 1

    logger.info("Detected %d BE GATES edges across %d files", gates_count, func_count)
    return gates_count

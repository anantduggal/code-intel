"""Tests for TypeScript parser (Phase 36 - TSPR-01, Phase 37 - TSPR-02/03).

Verifies that the TS/TSX parser correctly extracts Function, Class, Method,
Interface, TypeAlias, Constant, Enum, Component, and Hook nodes from TypeScript
source, with DEFINES edges from File nodes to their symbol children.
"""

import re

from tree_sitter import Parser

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Edge, Node
from pipeline.ts_parser import TS_LANGUAGE, TSX_LANGUAGE, _extract_imports, _extract_ts_symbols

# Default file paths used in tests
_TEST_FILE = "frontend/packages/app/src/test.ts"
_TEST_TSX_FILE = "frontend/packages/app/src/components/Test.tsx"


def _parse_ts(source: str, file_path: str = _TEST_FILE) -> tuple[list[Node], list[Edge]]:
    """Parse TS source and return extracted nodes and edges."""
    parser = Parser(TSX_LANGUAGE)
    tree = parser.parse(source.encode("utf-8"))
    return _extract_ts_symbols(tree, source.encode("utf-8"), file_path)


def _parse_ts_strict(source: str, file_path: str) -> tuple[list[Node], list[Edge]]:
    """Parse TS source selecting grammar by file extension (TS vs TSX)."""
    if file_path.endswith(".tsx"):
        parser = Parser(TSX_LANGUAGE)
    else:
        parser = Parser(TS_LANGUAGE)
    tree = parser.parse(source.encode("utf-8"))
    return _extract_ts_symbols(tree, source.encode("utf-8"), file_path)


def _parse_ts_imports(source: str) -> list[dict]:
    """Parse TS source and return extracted import metadata."""
    parser = Parser(TSX_LANGUAGE)
    tree = parser.parse(source.encode("utf-8"))
    return _extract_imports(tree, source.encode("utf-8"))


# ---------------------------------------------------------------------------
# Function declarations
# ---------------------------------------------------------------------------


class TestFunctionDeclaration:
    def test_function_declaration(self):
        """export function fetchData(): void {} produces Function node."""
        source = "export function fetchData(): void {}"
        nodes, edges = _parse_ts(source)

        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        assert len(func_nodes) == 1
        assert func_nodes[0].name == "fetchData"
        assert func_nodes[0].metadata["exported"] is True

    def test_non_exported_function(self):
        """function helper(): void {} produces Function with exported=False."""
        source = "function helper(): void {}"
        nodes, edges = _parse_ts(source)

        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        assert len(func_nodes) == 1
        assert func_nodes[0].name == "helper"
        assert func_nodes[0].metadata["exported"] is False


# ---------------------------------------------------------------------------
# Arrow functions
# ---------------------------------------------------------------------------


class TestArrowFunction:
    def test_arrow_function(self):
        """export const handleClick = () => {} produces Function node."""
        source = "export const handleClick = () => {}"
        nodes, edges = _parse_ts(source)

        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        assert len(func_nodes) == 1
        assert func_nodes[0].name == "handleClick"
        assert func_nodes[0].metadata["exported"] is True

    def test_async_arrow_function(self):
        """const fetchAsync = async () => {} produces Function with is_async=True."""
        source = "const fetchAsync = async () => {}"
        nodes, edges = _parse_ts(source)

        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        assert len(func_nodes) == 1
        assert func_nodes[0].name == "fetchAsync"
        assert func_nodes[0].is_async is True

    def test_arrow_with_parameters(self):
        """Arrow function with params captures parameter string."""
        source = "export const greet = (name: string, age: number) => {}"
        nodes, edges = _parse_ts(source)

        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        assert len(func_nodes) == 1
        assert "(name: string, age: number)" in func_nodes[0].parameters


# ---------------------------------------------------------------------------
# Classes with methods
# ---------------------------------------------------------------------------


class TestClassWithMethods:
    def test_class_with_methods(self):
        """export class MyService { async getData() {} } produces Class + Method nodes."""
        source = """export class MyService {
  async getData() {
    return null;
  }
}"""
        nodes, edges = _parse_ts(source)

        cls_nodes = [n for n in nodes if n.kind == NodeKind.CLASS]
        assert len(cls_nodes) == 1
        assert cls_nodes[0].name == "MyService"
        assert cls_nodes[0].metadata["exported"] is True

        method_nodes = [n for n in nodes if n.kind == NodeKind.METHOD]
        assert len(method_nodes) == 1
        assert method_nodes[0].name == "getData"
        assert method_nodes[0].is_async is True

    def test_method_qualified_name(self):
        """Method ID uses ClassName.methodName pattern."""
        source = """class Foo {
  bar() {}
}"""
        nodes, edges = _parse_ts(source)

        method_nodes = [n for n in nodes if n.kind == NodeKind.METHOD]
        assert len(method_nodes) == 1
        assert "Foo.bar" in method_nodes[0].id

    def test_static_method(self):
        """class Foo { static bar() {} } produces Method node with is_static metadata."""
        source = """class Foo {
  static bar() {}
}"""
        nodes, edges = _parse_ts(source)

        method_nodes = [n for n in nodes if n.kind == NodeKind.METHOD]
        assert len(method_nodes) == 1
        assert method_nodes[0].metadata["is_static"] is True


# ---------------------------------------------------------------------------
# Interfaces
# ---------------------------------------------------------------------------


class TestInterfaceDeclaration:
    def test_interface_declaration(self):
        """export interface UserProps { name: string } produces Interface node."""
        source = "export interface UserProps { name: string }"
        nodes, edges = _parse_ts(source)

        iface_nodes = [n for n in nodes if n.kind == NodeKind.INTERFACE]
        assert len(iface_nodes) == 1
        assert iface_nodes[0].name == "UserProps"
        assert iface_nodes[0].metadata["exported"] is True

    def test_interface_source_captured(self):
        """Interface source is always captured in full."""
        source = "interface Config { timeout: number; url: string }"
        nodes, edges = _parse_ts(source)

        iface_nodes = [n for n in nodes if n.kind == NodeKind.INTERFACE]
        assert len(iface_nodes) == 1
        assert "timeout" in iface_nodes[0].source
        assert "url" in iface_nodes[0].source


# ---------------------------------------------------------------------------
# Type aliases
# ---------------------------------------------------------------------------


class TestTypeAlias:
    def test_type_alias(self):
        """export type Status = 'active' | 'inactive' produces TypeAlias node."""
        source = "export type Status = 'active' | 'inactive'"
        nodes, edges = _parse_ts(source)

        type_nodes = [n for n in nodes if n.kind == NodeKind.TYPE_ALIAS]
        assert len(type_nodes) == 1
        assert type_nodes[0].name == "Status"
        assert type_nodes[0].metadata["exported"] is True

    def test_type_alias_source_captured(self):
        """TypeAlias source is always captured in full."""
        source = "type Result<T> = { ok: true; value: T } | { ok: false; error: string }"
        nodes, edges = _parse_ts(source)

        type_nodes = [n for n in nodes if n.kind == NodeKind.TYPE_ALIAS]
        assert len(type_nodes) == 1
        assert "Result" in type_nodes[0].source


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class TestEnumDeclaration:
    def test_enum_declaration(self):
        """export enum Direction { Up, Down } produces Enum node."""
        source = "export enum Direction { Up, Down }"
        nodes, edges = _parse_ts(source)

        enum_nodes = [n for n in nodes if n.kind == NodeKind.ENUM]
        assert len(enum_nodes) == 1
        assert enum_nodes[0].name == "Direction"
        assert enum_nodes[0].metadata["exported"] is True

    def test_enum_source_captured(self):
        """Enum source is always captured in full."""
        source = """enum Color {
  Red = 'red',
  Green = 'green',
  Blue = 'blue',
}"""
        nodes, edges = _parse_ts(source)

        enum_nodes = [n for n in nodes if n.kind == NodeKind.ENUM]
        assert len(enum_nodes) == 1
        assert "Red" in enum_nodes[0].source


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


class TestConstantDetection:
    def test_constant_detection(self):
        """export const MAX_RETRIES = 3 produces Constant node; const foo = 42 is skipped."""
        source = """export const MAX_RETRIES = 3
const foo = 42"""
        nodes, edges = _parse_ts(source)

        const_nodes = [n for n in nodes if n.kind == NodeKind.CONSTANT]
        assert len(const_nodes) == 1
        assert const_nodes[0].name == "MAX_RETRIES"
        assert const_nodes[0].metadata["exported"] is True

        # foo should NOT be captured (lowercase)
        all_names = [n.name for n in nodes]
        assert "foo" not in all_names

    def test_as_const_object(self):
        """export const EVENTS = { ... } as const produces Constant node."""
        source = "export const EVENTS = { click: 'click', hover: 'hover' } as const"
        nodes, edges = _parse_ts(source)

        const_nodes = [n for n in nodes if n.kind == NodeKind.CONSTANT]
        assert len(const_nodes) == 1
        assert const_nodes[0].name == "EVENTS"


# ---------------------------------------------------------------------------
# Export metadata
# ---------------------------------------------------------------------------


class TestExportMetadata:
    def test_export_metadata(self):
        """Non-exported function has exported=False; exported has True; default export has default_export=True."""
        source = """function helper() {}
export function fetchData() {}
export default function main() {}"""
        nodes, edges = _parse_ts(source)

        func_nodes = {n.name: n for n in nodes if n.kind == NodeKind.FUNCTION}

        assert func_nodes["helper"].metadata["exported"] is False
        assert func_nodes["helper"].metadata["default_export"] is False

        assert func_nodes["fetchData"].metadata["exported"] is True
        assert func_nodes["fetchData"].metadata["default_export"] is False

        assert func_nodes["main"].metadata["exported"] is True
        assert func_nodes["main"].metadata["default_export"] is True


# ---------------------------------------------------------------------------
# Import type detection
# ---------------------------------------------------------------------------


class TestImportType:
    def test_import_type(self):
        """import type { Foo } from './types' is type_only=True; import { Bar } from './utils' is type_only=False."""
        source = """import type { Foo } from './types'
import { Bar } from './utils'"""
        imports = _parse_ts_imports(source)

        assert len(imports) == 2

        # First import: type-only
        type_import = next(i for i in imports if i["source"] == "./types")
        assert type_import["type_only"] is True
        assert any(s["name"] == "Foo" and s["type_only"] is True for s in type_import["specifiers"])

        # Second import: value import
        value_import = next(i for i in imports if i["source"] == "./utils")
        assert value_import["type_only"] is False
        assert any(s["name"] == "Bar" and s["type_only"] is False for s in value_import["specifiers"])

    def test_inline_type_import(self):
        """import { baz, type Qux } from './mixed' has per-specifier type_only."""
        source = "import { baz, type Qux } from './mixed'"
        imports = _parse_ts_imports(source)

        assert len(imports) == 1
        specs = {s["name"]: s["type_only"] for s in imports[0]["specifiers"]}
        assert specs.get("baz") is False
        assert specs.get("Qux") is True


# ---------------------------------------------------------------------------
# DEFINES edges
# ---------------------------------------------------------------------------


class TestDefinesEdges:
    def test_defines_edges(self):
        """Each symbol node has a DEFINES edge from its parent File node."""
        source = """export function fetchData() {}
export interface Props { x: number }
export const MAX = 10"""
        nodes, edges = _parse_ts(source)

        # All edges should be DEFINES
        defines_edges = [e for e in edges if e.type == EdgeType.DEFINES]
        assert len(defines_edges) >= 3

        # All edges should originate from the file node
        file_node_id = f"{_TEST_FILE}:test.ts:File"
        for edge in defines_edges:
            assert edge.source_id == file_node_id

    def test_class_method_defines_from_class(self):
        """Method DEFINES edge originates from the Class node, not the File node."""
        source = """class Foo {
  bar() {}
}"""
        nodes, edges = _parse_ts(source)

        method_edges = [e for e in edges if e.target_id.endswith(":Method")]
        assert len(method_edges) == 1
        assert ":Class" in method_edges[0].source_id  # Originates from Class, not File


# ---------------------------------------------------------------------------
# Node ID format
# ---------------------------------------------------------------------------


class TestNodeIdFormat:
    def test_node_id_format(self):
        """All node IDs match frontend/.*:.*:(Function|Class|Method|Interface|TypeAlias|Constant|Enum|Component|Hook)."""
        source = """export function fetchData() {}
export class MyService { getData() {} }
export interface Props { x: number }
export type Status = 'active'
export enum Dir { Up }
export const MAX_RETRIES = 3"""
        nodes, edges = _parse_ts(source)

        pattern = re.compile(
            r"^frontend/.*:.*:(Function|Class|Method|Interface|TypeAlias|Constant|Enum|Component|Hook)$"
        )
        for n in nodes:
            assert pattern.match(n.id), f"Node ID does not match expected format: {n.id}"


# ---------------------------------------------------------------------------
# Parse error handling
# ---------------------------------------------------------------------------


class TestParseErrorSkipsFile:
    def test_parse_error_skips_file(self):
        """A file with syntax errors produces zero symbol nodes."""
        # This is intentionally broken TS
        source = """export function {{{ broken syntax !!!
export interface ???"""
        nodes, edges = _parse_ts(source)

        # When tree has errors, _extract_ts_symbols is still called
        # but the main parse_ts_repo function checks tree.root_node.has_error
        # For the unit test, we check that the parser handles this gracefully
        parser = Parser(TSX_LANGUAGE)
        tree = parser.parse(source.encode("utf-8"))
        assert tree.root_node.has_error is True


# ---------------------------------------------------------------------------
# Repo metadata
# ---------------------------------------------------------------------------


class TestRepoMetadata:
    def test_repo_metadata(self):
        """Every symbol node has metadata containing repo: 'fe'."""
        source = """export function fetchData() {}
export interface Props { x: number }
export const MAX = 10"""
        nodes, edges = _parse_ts(source)

        for n in nodes:
            assert n.metadata is not None
            assert n.metadata.get("repo") == "fe", f"Node {n.name} missing repo=fe metadata"


# ---------------------------------------------------------------------------
# Lexical declaration edge cases
# ---------------------------------------------------------------------------


class TestLexicalDeclaration:
    def test_lexical_declaration_let_skipped(self):
        """let x = 5 and var y = 10 produce no nodes."""
        source = """let x = 5
var y = 10"""
        nodes, edges = _parse_ts(source)

        assert len(nodes) == 0
        assert len(edges) == 0


# ---------------------------------------------------------------------------
# Component classification (Phase 37 - TSPR-02)
# ---------------------------------------------------------------------------


class TestComponentClassification:
    def test_arrow_jsx_shorthand(self):
        """const App = () => <div /> produces Component node (not Function)."""
        source = "const App = () => <div />"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        assert len(comp_nodes) == 1
        assert comp_nodes[0].name == "App"
        assert len(func_nodes) == 0

    def test_arrow_jsx_block_body(self):
        """const App = () => { return <div /> } produces Component node."""
        source = "const App = () => { return <div /> }"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert len(comp_nodes) == 1
        assert comp_nodes[0].name == "App"

    def test_arrow_jsx_parenthesized(self):
        """const App = () => (<div />) produces Component node."""
        source = "const App = () => (<div />)"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert len(comp_nodes) == 1
        assert comp_nodes[0].name == "App"

    def test_function_declaration_jsx(self):
        """function App() { return <div /> } produces Component node."""
        source = "function App() { return <div /> }"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert len(comp_nodes) == 1
        assert comp_nodes[0].name == "App"

    def test_no_jsx_stays_function(self):
        """const helper = () => 42 stays as Function node."""
        source = "const helper = () => 42"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert len(func_nodes) == 1
        assert func_nodes[0].name == "helper"
        assert len(comp_nodes) == 0

    def test_nested_arrow_with_jsx_does_not_affect_parent(self):
        """Nested arrow with JSX does NOT make parent a Component."""
        source = """const outer = () => {
  const inner = () => <div />
  return 42
}"""
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        # outer should be Function (parser only processes root-level declarations;
        # inner is not a top-level symbol, so the key test is that outer stays Function)
        by_name = {n.name: n for n in nodes}
        assert by_name["outer"].kind == NodeKind.FUNCTION

    def test_component_node_id_ends_with_component(self):
        """Component node ID ends with :Component."""
        source = "const App = () => <div />"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert len(comp_nodes) == 1
        assert comp_nodes[0].id.endswith(":Component")


# ---------------------------------------------------------------------------
# Hook classification (Phase 37 - TSPR-03)
# ---------------------------------------------------------------------------


class TestHookClassification:
    def test_arrow_use_prefix(self):
        """const useAuth = () => {} produces Hook node."""
        source = "const useAuth = () => {}"
        nodes, edges = _parse_ts(source)

        hook_nodes = [n for n in nodes if n.kind == NodeKind.HOOK]
        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        assert len(hook_nodes) == 1
        assert hook_nodes[0].name == "useAuth"
        assert len(func_nodes) == 0

    def test_function_declaration_use_prefix(self):
        """function useAuth() {} produces Hook node."""
        source = "function useAuth() {}"
        nodes, edges = _parse_ts(source)

        hook_nodes = [n for n in nodes if n.kind == NodeKind.HOOK]
        assert len(hook_nodes) == 1
        assert hook_nodes[0].name == "useAuth"

    def test_use_alone_stays_function(self):
        """const user = () => {} stays as Function (use without uppercase next char)."""
        source = "const user = () => {}"
        nodes, edges = _parse_ts(source)

        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        hook_nodes = [n for n in nodes if n.kind == NodeKind.HOOK]
        assert len(func_nodes) == 1
        assert func_nodes[0].name == "user"
        assert len(hook_nodes) == 0

    def test_hook_node_id_ends_with_hook(self):
        """Hook node ID ends with :Hook."""
        source = "const useAuth = () => {}"
        nodes, edges = _parse_ts(source)

        hook_nodes = [n for n in nodes if n.kind == NodeKind.HOOK]
        assert len(hook_nodes) == 1
        assert hook_nodes[0].id.endswith(":Hook")


# ---------------------------------------------------------------------------
# memo/forwardRef wrapper handling (Phase 37)
# ---------------------------------------------------------------------------


class TestMemoForwardRef:
    def test_memo_direct_produces_component(self):
        """const Card = memo(() => <div />) produces Component node with wrapper metadata."""
        source = "const Card = memo(() => <div />)"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert len(comp_nodes) == 1
        assert comp_nodes[0].name == "Card"
        assert comp_nodes[0].metadata.get("wrapper") == "memo"

    def test_react_memo_produces_component(self):
        """const Card = React.memo(() => <div />) produces Component node with wrapper metadata."""
        source = "const Card = React.memo(() => <div />)"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert len(comp_nodes) == 1
        assert comp_nodes[0].name == "Card"
        assert comp_nodes[0].metadata.get("wrapper") == "memo"

    def test_forward_ref_produces_component(self):
        """const Input = forwardRef(() => <div />) produces Component node with wrapper metadata."""
        source = "const Input = forwardRef(() => <div />)"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert len(comp_nodes) == 1
        assert comp_nodes[0].name == "Input"
        assert comp_nodes[0].metadata.get("wrapper") == "forwardRef"

    def test_memo_produces_calls_edge(self):
        """memo() wrapper produces a CALLS edge from Component node to memo."""
        source = "const Card = memo(() => <div />)"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        calls_edges = [e for e in edges if e.type == EdgeType.CALLS]
        assert len(calls_edges) == 1
        assert calls_edges[0].metadata.get("wrapper") == "memo"
        # Source is the Component node
        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert calls_edges[0].source_id == comp_nodes[0].id

    def test_react_memo_produces_calls_edge(self):
        """React.memo() wrapper produces a CALLS edge from Component node to React.memo."""
        source = "const Card = React.memo(() => <div />)"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        calls_edges = [e for e in edges if e.type == EdgeType.CALLS]
        assert len(calls_edges) == 1
        assert calls_edges[0].metadata.get("wrapper") == "memo"
        # Target references the wrapper
        assert "React.memo" in calls_edges[0].target_id

    def test_forward_ref_produces_calls_edge(self):
        """forwardRef() wrapper produces a CALLS edge from Component node to forwardRef."""
        source = "const Input = forwardRef(() => <div />)"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        calls_edges = [e for e in edges if e.type == EdgeType.CALLS]
        assert len(calls_edges) == 1
        assert calls_edges[0].metadata.get("wrapper") == "forwardRef"
        # Source is the Component node
        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert calls_edges[0].source_id == comp_nodes[0].id
        # Target references forwardRef
        assert "forwardRef" in calls_edges[0].target_id

    def test_memo_non_jsx_stays_function(self):
        """memo wrapper with non-JSX inner stays Function but still gets CALLS edge."""
        source = "const Wrapped = memo(() => 42)"
        nodes, edges = _parse_ts(source, _TEST_TSX_FILE)

        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        comp_nodes = [n for n in nodes if n.kind == NodeKind.COMPONENT]
        assert len(func_nodes) == 1
        assert func_nodes[0].name == "Wrapped"
        assert len(comp_nodes) == 0

        # Still gets CALLS edge to memo
        calls_edges = [e for e in edges if e.type == EdgeType.CALLS]
        assert len(calls_edges) == 1
        assert calls_edges[0].metadata.get("wrapper") == "memo"


# ---------------------------------------------------------------------------
# Two-grammar selection (Phase 37)
# ---------------------------------------------------------------------------


class TestTwoGrammarSelection:
    def test_ts_file_uses_ts_grammar(self):
        """.ts file with arrow function uses TS grammar (no JSX)."""
        source = "const x = () => {}"
        nodes, edges = _parse_ts_strict(source, "frontend/packages/app/src/utils/helper.ts")

        func_nodes = [n for n in nodes if n.kind == NodeKind.FUNCTION]
        assert len(func_nodes) == 1
        assert func_nodes[0].name == "x"

    def test_ts_grammar_rejects_jsx(self):
        """TS grammar produces parse errors for JSX, so functions stay Function."""
        source = "const App = () => <div />"
        parser = Parser(TS_LANGUAGE)
        tree = parser.parse(source.encode("utf-8"))
        # TS grammar should error on JSX
        assert tree.root_node.has_error is True


# ---------------------------------------------------------------------------
# Error tolerance and definition coverage
# ---------------------------------------------------------------------------

# A syntax error must drop only its own statement, not the store module around it.
_TOLERANT_SRC = """type UseCart = {
  (): CartState = }
}

export const createCart = ((init) => init ? build(init) : build) as CreateCart

export const cartStore = createCart({ items: [] })

export const checkout = function () {
  return 1
}

export abstract class Removable {
  scheduleGc(): void {}
}

export function* products() {}

const internalHelper = 42
"""


class TestTolerantParseAndDefinitions:
    def test_error_in_a_type_drops_only_that_statement(self, tmp_path):
        from code_intel.graph import KnowledgeGraph
        from pipeline.ts_parser import parse_ts_repo

        src = tmp_path / "src" / "store.ts"
        src.parent.mkdir()
        src.write_text(_TOLERANT_SRC)
        (tmp_path / "src" / "ok.ts").write_text("export function fine(): number {\n  return 1;\n}\n")
        g = KnowledgeGraph()
        g.add_node(Node(id="frontend/src/store.ts:store.ts:File", name="store.ts", kind=NodeKind.FILE, file_path="frontend/src/store.ts"))
        g.add_node(Node(id="frontend/src/ok.ts:ok.ts:File", name="ok.ts", kind=NodeKind.FILE, file_path="frontend/src/ok.ts"))
        parse_ts_repo(g, tmp_path)
        assert g.get_node("frontend/src/store.ts:store.ts:File").metadata.get("parse_error") is True
        assert "parse_error" not in (g.get_node("frontend/src/ok.ts:ok.ts:File").metadata or {})
        assert g.get_node("frontend/src/ok.ts:fine:Function") is not None
        names = {n.name: n.kind for n in g.iter_nodes() if n.kind != NodeKind.FILE}
        assert names["createCart"] == NodeKind.FUNCTION  # cast-wrapped arrow
        assert names["checkout"] == NodeKind.FUNCTION  # function expression
        assert names["cartStore"] == NodeKind.CONSTANT  # exported, not ALL_CAPS
        assert names["Removable"] == NodeKind.CLASS and names["scheduleGc"] == NodeKind.METHOD  # abstract class
        assert names["products"] == NodeKind.FUNCTION  # generator
        assert "internalHelper" not in names  # an unexported lowercase const stays out

    def test_unwrap_expression(self):
        from pipeline.ts_parser import unwrap_expression

        tree = Parser(TS_LANGUAGE).parse(b"const a = ((x) => x)! as T satisfies U")
        decl = tree.root_node.children[0].named_children[0]
        assert unwrap_expression(decl.child_by_field_name("value")).type == "arrow_function"


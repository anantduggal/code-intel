"""C and C++ plug-ins (L1): a definition matrix on a synthetic shop repository mixing C and C++, which grammar reads a
header, preprocessor conditions and twins, DEFINES for out-of-line members, the dead-code skip, and the grammar-missing
path."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from pipeline.languages.cfamily import CPlugin, CppPlugin, is_test_path, source_language
from pipeline.languages.cfamily_emit import ClassIndex, Emitter, ParsedFile, Scope, collect_classes
from pipeline.languages.cfamily_macros import _Rewriter, _strip_calls, macro_rewriter
from pipeline.languages.cfamily_text import better_namespace, namespace_at, text_guard, text_namespaces

FILES = {
    "src/cart.h": """
        /* Cart API. */
        #ifndef SHOP_CART_H
        #define SHOP_CART_H

        #ifdef __cplusplus
        extern "C" {
        #endif

        #define CART_MAX 64
        #define CART_EMPTY(c) ((c)->count == 0)
        #define CART_API extern
        #define CART_SWAP(a, b)  \\
          do { int t_ = (a);  /* keep a */ \\
               (a) = (b); (b) = t_; } while (0)

        /* A cart line. */
        typedef struct line {
            int sku;
            int qty;
            struct note { char text[16]; } note;
        } line;

        typedef struct {
            line lines[CART_MAX];
            int count;
        } cart;

        enum status { OPEN, CLOSED };
        typedef int (*price_fn)(const line *l);

        int cart_total(const cart *c);
        extern int cart_count;

        #ifdef __cplusplus
        namespace shop_c { inline int cpp_only() { return 1; } }
        #else
        #define CART_C_ONLY 1
        #endif

        #ifdef __cplusplus
        }
        #endif

        #endif
    """,
    "src/cart.c": """
        #include "cart.h"

        int cart_count = 0;
        static const int weights[] = {1, 2, 3};
        void (*on_change)(cart *c);

        /* Sum of line prices. */
        int cart_total(const cart *c) {
            return c->count;
        }

        static int (helper)(int x) {
            return x;
        }

        #if defined(_WIN32)
        static const char *sep(void) { return "\\\\"; }
        #else
        static const char *sep(void) { return "/"; }
        #endif

        int *slot(cart *c, int i) { return &c->lines[i].qty; }

        #ifndef CART_PAGE
        #define CART_PAGE 20
        #endif

        CART_API price_fn cart_pricer(void) { return 0; }

        int cart_sum(const cart *c) {
        #define CART_ADD(i) total += c->lines[i].qty
          int total = 0;
          CART_ADD(0);
        #undef CART_ADD
          return total;
        }
    """,
    "src/store.h": """
        #pragma once
        #include <string>

        namespace shop {
        namespace pricing {

        /// Prices a cart.
        class Pricer {
         public:
          Pricer();
          ~Pricer();
          int price(int sku) const { return sku; }
          virtual int discount(int sku) = 0;
          bool operator==(const Pricer& other) const;
          static constexpr int kBase = 3;
          explicit operator bool() const { return true; }
          enum : unsigned { kFlag = 1 };
          static int created;
          struct Rule { int pct; };
          using Money = long;
          friend void swap(Pricer& a, Pricer& b) {}
         private:
          int rate_;
        };

        template <typename T>
        T clamp(T v, T lo, T hi) { return v < lo ? lo : (v > hi ? hi : v); }

        enum class Tier { Basic, Gold };
        using Cents = long;

        }  // namespace pricing
        }  // namespace shop
    """,
    "src/store.cc": """
        #include "store.h"

        namespace shop {
        namespace pricing {

        int Pricer::created = 0;

        Pricer::Pricer() : rate_(1) {}

        Pricer::~Pricer() {}

        bool Pricer::operator==(const Pricer& other) const { return rate_ == other.rate_; }

        namespace {
        int local_helper() { return 1; }
        }  // namespace

        }  // namespace pricing
        }  // namespace shop

        int shop::pricing::Pricer::discount(int sku) { return sku; }

        namespace checkout {
        int total(int n) { return n; }
        }

        int checkout::refund(int n) { return -n; }
    """,
    "tests/cart_test.c": """
        #include "../src/cart.h"
        int test_total(void) { return 0; }
    """,
    "src/api.hpp": """
        #pragma once
        #define SHOP_EXPORT __attribute__((visibility("default")))
        #define SHOP_BEGIN_NAMESPACE \\
          namespace shop {         \\
          inline namespace v2 {
        #define SHOP_END_NAMESPACE \\
          }                      \\
          }
        #define SHOP_BEGIN_EXPORT
        #define SHOP_CONSTEXPR constexpr
        #define SHOP_ATTR(x) __attribute__((x))
        #define SHOP_REQUIRES(...) SHOP_ATTR(requires_capability(__VA_ARGS__))

        SHOP_BEGIN_NAMESPACE
        SHOP_BEGIN_EXPORT
        class SHOP_EXPORT Store {
         public:
          int open() { return 1; }
          void close() SHOP_REQUIRES(lock_) { open(); }
          int lock_ SHOP_REQUIRES(lock_);
        };
        int visit(Store& s) { return s.open(); }
        SHOP_CONSTEXPR SHOP_EXPORT Store make_store() { return Store(); }
        SHOP_END_NAMESPACE
    """,
    "tests/store_test.cc": """
        #include "../src/store.h"
        TEST(Pricer, AppliesDiscounts) {
          EXPECT_EQ(1, 1);
        }
        class DB {
         public:
          DB() = default;
          DB(const DB&) = delete;
        };
    """,
    "src/parser.c": """
        void forstat (int ls, int line) {
          switch (ls) {
            case '=': fornum(ls, line); break;
            default: luaX_syntaxerror(ls, LUA_QL("=") " or " LUA_QL("in") " expected");
          }
          check_match(ls, line);
        }

        static void localstat (int ls) {
          int v = 0;
        }

        int statement (int ls) {
          return ls;
        }
    """,
    "tools/report.py": """
        def report():
            return 1
    """,
}


def _repo(root: Path) -> Path:
    repo = root / "shop"
    for rel, src in FILES.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src).lstrip())
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*g, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*g, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def _line(rel: str, needle: str) -> int:
    lines = textwrap.dedent(FILES[rel]).lstrip().splitlines()
    return next(i for i, ln in enumerate(lines, 1) if needle in ln)


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory):
    pytest.importorskip("tree_sitter_c")
    pytest.importorskip("tree_sitter_cpp")
    from code_intel.graph_diff import load_graph

    root = tmp_path_factory.mktemp("cfamily")
    repo = _repo(root)
    db = root / "out" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert res.exit_code == 0, res.output
    return repo, db, load_graph(db.parent)


def _node(g, node_id: str):
    n = g.get_node(node_id)
    assert n is not None, f"{node_id} not in {sorted(i for i in g.node_ids() if i.startswith(node_id.split(':')[0]))}"
    return n


@pytest.fixture(scope="module")
def graph(built):
    return built[2]


# -- C -----------------------------------------------------------------------------------------------------------------


def test_a_c_function_has_its_plain_name_parameters_and_comment(graph) -> None:
    total = _node(graph, "src/cart.c:cart_total:Function")
    assert total.metadata["language"] == "c" and total.metadata["exported"] is True
    assert total.qualified_name == "cart_total" and total.parameters == "(const cart *c)"
    assert total.docstring == "Sum of line prices."


def test_declarators_around_a_function_name_do_not_hide_it(graph) -> None:
    assert _node(graph, "src/cart.c:helper:Function").metadata["static"] is True  # `static int (helper)(int x)`
    assert _node(graph, "src/cart.c:slot:Function").kind == NodeKind.FUNCTION  # `int *slot(...)` returns a pointer


def test_globals_are_variables(graph) -> None:
    for var in ("cart_count", "weights", "on_change"):  # a function-pointer variable included
        assert _node(graph, f"src/cart.c:{var}:Constant").metadata["variable"] is True
    assert _node(graph, "src/cart.c:weights:Constant").metadata["const"] is True


def test_struct_tags_typedefs_and_enums_are_types(graph) -> None:
    line = _node(graph, "src/cart.h:struct line:Class")
    assert line.metadata["kind"] == "struct" and line.docstring == "A cart line."
    assert _node(graph, "src/cart.h:struct note:Class").name == "note"  # nested in another struct
    assert _node(graph, "src/cart.h:cart:TypeAlias")  # an anonymous struct is named by its typedef only
    assert _node(graph, "src/cart.h:price_fn:TypeAlias")
    assert _node(graph, "src/cart.h:enum status:Enum")
    assert not [i for i in graph.node_ids() if i.startswith("src/cart.h:") and ":Class" in i and "struct " not in i]


def test_a_typedef_naming_its_own_struct_is_one_symbol(graph) -> None:
    # `typedef struct line {..} line;` names one type twice in one place: the record says the typedef is there
    assert _node(graph, "src/cart.h:struct line:Class").metadata["typedef"] is True
    assert "src/cart.h:line:TypeAlias" not in graph.node_ids()


def test_macros_are_symbols_and_the_include_guard_is_not(graph) -> None:
    assert _node(graph, "src/cart.h:CART_MAX!:Constant").metadata["macro"] is True
    empty = _node(graph, "src/cart.h:CART_EMPTY!:Function")
    assert empty.parameters == "(c)" and empty.start_line == empty.end_line == _line("src/cart.h", "CART_EMPTY(c)")
    assert not [i for i in graph.node_ids() if "SHOP_CART_H" in i]


def test_a_macro_is_named_from_its_define_text(graph) -> None:
    # a comment before a line continuation breaks the grammar's parse of the #define, not its name
    swap = _node(graph, "src/cart.h:CART_SWAP!:Function")
    assert swap.parameters == "(a, b)" and not [i for i in graph.node_ids() if i.startswith("src/cart.h:b!")]


def test_a_macro_given_a_default_further_down_is_conditional_not_a_guard(graph) -> None:
    # `#ifndef X` / `#define X 20` further down a file
    assert _node(graph, "src/cart.c:CART_PAGE!:Constant").metadata["cfg"] == ["!defined(CART_PAGE)"]


def test_a_define_inside_a_function_body_is_a_macro_of_the_file(graph) -> None:
    assert _node(graph, "src/cart.c:CART_ADD!:Function").parameters == "(i)"


def test_cplusplus_branches_follow_the_files_language(graph) -> None:
    # `__cplusplus` is defined exactly when a file is read as C++: in a C header its branch is never compiled, and the
    # #else branch always is
    assert not [i for i in graph.node_ids() if "cpp_only" in i or "shop_c" in i]
    assert "cfg" not in _node(graph, "src/cart.h:CART_C_ONLY!:Constant").metadata


def test_a_specifier_macro_before_a_return_type_reads_as_the_specifier(graph) -> None:
    # `CART_API price_fn cart_pricer(..)` with CART_API defined `extern`: the function is cart_pricer, not price_fn
    assert _node(graph, "src/cart.c:cart_pricer:Function").metadata["exported"] is True
    assert "src/cart.c:price_fn:Function" not in graph.node_ids()


def test_prototypes_and_extern_declarations_are_not_definitions(graph) -> None:
    ids = graph.node_ids()
    assert "src/cart.h:cart_total:Function" not in ids and "src/cart.h:cart_count:Constant" not in ids


# -- the preprocessor ------------------------------------------------------------------------------------------------


def test_twins_in_two_branches_carry_their_conditions(graph) -> None:
    first = _node(graph, "src/cart.c:sep:Function")
    second = _node(graph, "src/cart.c:sep#2:Function")
    assert second.start_line == _line("src/cart.c", 'return "/"')
    assert first.metadata["cfg"] == ["defined(_WIN32)"]
    assert second.metadata["cfg"] == ["!(defined(_WIN32))"]


def test_the_include_guard_and_the_extern_c_idiom_are_not_conditions(graph) -> None:
    assert "cfg" not in _node(graph, "src/cart.h:CART_MAX!:Constant").metadata
    assert "cfg" not in _node(graph, "src/cart.h:enum status:Enum").metadata


def test_include_guard_is_read_from_the_text_too() -> None:
    # the grammar can wrap a whole header in an ERROR node; the guard is then found from the first two directives
    assert text_guard(b"/* x */\n#ifndef A_H_\n#define A_H_\nint f();\n#endif\n") == ("A_H_", 2)
    assert text_guard(b"#if !defined(B_H)\n#define B_H\n#endif\n") == ("B_H", 1)
    # a default value is not a guard: the #define has a body, or it is not the file's first directive
    assert text_guard(b"#ifndef MAXCAP\n#define MAXCAP 32\n#endif\n") == ("", -1)
    assert text_guard(b"#include <a.h>\n#ifndef X\n#define X\n#endif\n") == ("", -1)


# -- C++ -----------------------------------------------------------------------------------------------------------------


def test_cpp_names_carry_their_namespaces_and_classes(graph) -> None:
    pricer = _node(graph, "src/store.h:shop::pricing::Pricer:Class")
    assert pricer.metadata["language"] == "cpp" and pricer.metadata["kind"] == "class"
    assert pricer.docstring == "Prices a cart."
    price = _node(graph, "src/store.h:shop::pricing::Pricer::price:Method")
    assert price.metadata["access"] == "public" and price.qualified_name == "shop::pricing::Pricer::price"


def test_class_members_are_static_data_nested_types_and_aliases(graph) -> None:
    assert _node(graph, "src/store.h:shop::pricing::Pricer::kBase:Constant").metadata["static"] is True
    assert _node(graph, "src/store.h:shop::pricing::Pricer::Rule:Class")
    assert _node(graph, "src/store.h:shop::pricing::Pricer::Money:TypeAlias")


def test_member_declarations_without_a_definition_are_not_symbols(graph) -> None:
    # the out-of-class ones, a static member without a value, the instance field
    ids = graph.node_ids()
    for decl in ("created", "rate_", "Pricer", "~Pricer", "operator=="):
        assert f"src/store.h:shop::pricing::Pricer::{decl}:Method" not in ids
        assert f"src/store.h:shop::pricing::Pricer::{decl}:Constant" not in ids


def test_a_friend_defined_in_a_class_belongs_to_the_namespace(graph) -> None:
    assert _node(graph, "src/store.h:shop::pricing::swap:Function")


def test_templates_scoped_enums_and_using_aliases(graph) -> None:
    assert _node(graph, "src/store.h:shop::pricing::clamp:Function").metadata["template"] is True
    assert _node(graph, "src/store.h:shop::pricing::Tier:Enum").metadata["scoped"] is True
    assert _node(graph, "src/store.h:shop::pricing::Cents:TypeAlias")


def test_a_conversion_operator_is_named_by_its_type(graph) -> None:
    assert _node(graph, "src/store.h:shop::pricing::Pricer::operator bool:Method").parameters == "()"


def test_an_enum_with_no_name_is_no_symbol(graph) -> None:
    assert not [i for i in graph.node_ids() if (i.startswith("src/store.h:") and i.endswith("::Enum")) or "::::" in i]


def test_a_pure_virtual_declaration_is_the_method(graph) -> None:
    # an interface's method: nothing else declares it
    pure = _node(graph, "src/store.h:shop::pricing::Pricer::discount:Method")
    assert pure.metadata["abstract"] is True and pure.parameters == "(int sku)"


def test_out_of_line_definitions_are_members_of_their_class(graph) -> None:
    for m in ("Pricer", "~Pricer", "operator==", "discount"):  # constructor, destructor, operator, a fully qualified one
        assert _node(graph, f"src/store.cc:shop::pricing::Pricer::{m}:Method").metadata["out_of_line"] is True
    assert _node(graph, "src/store.cc:shop::pricing::Pricer::created:Constant").metadata["out_of_line"] is True


def test_a_qualified_name_with_no_such_class_is_a_namespace_function(graph) -> None:
    assert _node(graph, "src/store.cc:checkout::total:Function")
    assert _node(graph, "src/store.cc:checkout::refund:Function")


def test_an_anonymous_namespace_adds_no_segment(graph) -> None:
    assert _node(graph, "src/store.cc:shop::pricing::local_helper:Function")


def test_defines_comes_from_the_class_even_out_of_line(graph) -> None:
    parents: dict[str, list[str]] = {}
    for e in graph.iter_edges():
        if e.type == EdgeType.DEFINES:
            parents.setdefault(e.target_id, []).append(e.source_id)
    cls = "src/store.h:shop::pricing::Pricer:Class"
    assert parents["src/store.h:shop::pricing::Pricer::price:Method"] == [cls]
    # one parent: the class, though it is in another file
    assert parents["src/store.cc:shop::pricing::Pricer::discount:Method"] == [cls]
    assert parents["src/store.cc:shop::pricing::Pricer::created:Constant"] == [cls]
    assert parents["src/store.cc:checkout::refund:Function"] == ["src/store.cc:store.cc:File"]
    assert parents["src/cart.c:cart_total:Function"] == ["src/cart.c:cart.c:File"]


# -- what the grammar cannot read --------------------------------------------------------------------------------------


def test_macros_that_hide_syntax_are_rewritten_in_place(graph) -> None:
    """An export macro between `class` and the name, and a macro that opens namespaces, would make tree-sitter read a
    class as a function and lose the namespace; rewritten byte for byte, spans and source text stay as written."""
    store = _node(graph, "src/api.hpp:shop::Store:Class")  # the inline namespace v2 adds no segment
    assert store.start_line == _line("src/api.hpp", "class SHOP_EXPORT Store")
    assert store.source.startswith("class SHOP_EXPORT Store {")
    assert _node(graph, "src/api.hpp:shop::Store::open:Method")
    assert _node(graph, "src/api.hpp:shop::visit:Function")
    assert not [i for i in graph.node_ids() if i.startswith("src/api.hpp:") and "Store:Function" in i]


def test_an_attribute_only_macro_call_is_blanked(graph) -> None:
    # `void close() SHOP_REQUIRES(lock_);`: the method after it parses
    assert _node(graph, "src/api.hpp:shop::Store::close:Method")


def test_a_header_with_many_macros_needs_no_pattern_of_their_names() -> None:
    for size, trace_count in ((200, 40), (400, 40), (200, 80)):
        traces = b"".join(b"#define TRACE_%d(x)\n" % i for i in range(trace_count))
        registers = b"".join(b"#define REG_%d 0x%08x\n" % (i, i) for i in range(size))
        # One annotation calls another, and a specifier uses the last one found.
        header = registers + traces + b"#define LOG(x) TRACE_%d(x)\n#define LIB_API extern LOG(on)\n" % (trace_count - 1)
        with patch.object(re, "compile", wraps=re.compile) as compile_pattern:
            rewrite = macro_rewriter([header])
            assert rewrite(b"LIB_API int f(void) { TRACE_1(x) return REG_1; }") == b"extern  int f(void) {            return REG_1; }"
        compile_pattern.assert_not_called()


class _Annotations(set[bytes]):
    lookups = 0

    def __contains__(self, name: object) -> bool:
        self.lookups += 1
        return super().__contains__(name)


@pytest.mark.parametrize("size", [500, 1000, 2000])
@pytest.mark.parametrize("dense", [False, True], ids=["sparse", "dense"])
def test_each_word_is_looked_up_once_even_when_every_macro_is_used(size: int, dense: bool) -> None:
    class Specifiers(dict[bytes, bytes]):
        """A dict whose get method can be watched."""

    # A shared first letter would let the old pattern rule out all names at once.
    guards = [b"%c_GUARD_%05d" % (65 + i % 26, i) for i in range(size)]
    calls = [b"%c_CHECK_%05d" % (90 - i % 26, i) for i in range(size)]
    specs = Specifiers((name, b" " * len(name)) for name in guards)
    annotations = _Annotations(calls)
    used = size if dense else 1
    rest = b"other_guard_0 other_check_0(x) int f(int x);\n" * (size - used)
    src = b"".join(guards[i] + b" " + calls[i] + b"(x) int f(int x);\n" for i in range(used)) + rest
    rewrite = _Rewriter({}, set(), specs, annotations)
    with patch.object(specs, "get", wraps=specs.get) as lookup:
        assert rewrite(src) == (b" " * 31 + b"int f(int x);\n") * used + rest
    # Two calls per line. A blanked call removes two words before the specifier pass.
    assert (annotations.lookups, lookup.call_count) == (2 * size, 7 * size - 2 * used)


def test_raw_strings_are_skipped_before_looking_up_macros() -> None:
    for prefix in (b"", b"u8", b"u", b"U", b"L"):
        header = b"#define SPEC\n#define ANN(x)\n"
        if prefix:
            header += b"#define %s\n" % prefix
        rewrite = macro_rewriter([header])
        literal = prefix + b'R"tag(" SPEC " ANN(1) ")tag"'
        assert rewrite(literal + b" SPEC ANN(1)") == literal + b" " * 12
        call = b"ANN(" + literal + b")"
        assert rewrite(call) == b" " * len(call)


def test_a_macro_ending_in_r_can_precede_an_ordinary_string() -> None:
    rewrite = macro_rewriter([b"#define TAGR\n#define u8TAGR\n#define u8R\n#define SPEC\n"])
    assert rewrite(b'TAGR"(a)" u8TAGR"(" SPEC ")"') == b'    "(a)"       "("      ")"'
    assert rewrite(b'u8R"(a)"') == b'   "(a)"'


def test_ordinary_calls_do_not_need_a_python_lookup_per_name() -> None:
    names = _Annotations({b"ATTR", b"TRACE"})
    body = b"ordinary(x) " * 1000
    assert _strip_calls(body, names) == body
    assert names.lookups == 0


def test_annotation_calls_inside_other_calls_leave_the_outer_word_alone() -> None:
    names = {b"TRACE_1"}
    assert _strip_calls(b"X TRACE_1 (a) FOO(TRACE_1(a)) TRACE_10(b)", names) == b"X   FOO( ) TRACE_10(b)"
    assert _strip_calls(b"XTRACE_1(a) TRACE_1(b)TRACE_1(c)", names) == b"XTRACE_1(a)   "
    assert _strip_calls(b"FOO(TRACE_1(a)", names) == b"FOO( "
    assert _strip_calls(b"FOO(TRACE_1(a", names) is None
    # Removing B exposes another invocation, including one without a closing parenthesis.
    assert _strip_calls(b"A B(1) (2)", {b"A", b"B"}) == b" "
    assert _strip_calls(b"A B(1) (2", {b"A", b"B"}) is None


def test_specifier_macros_before_a_return_type_become_their_specifiers(graph) -> None:
    # `SHOP_CONSTEXPR SHOP_EXPORT Store make_store()`: `constexpr` and spaces, so the name is right
    assert _node(graph, "src/api.hpp:shop::make_store:Function").start_line == _line("src/api.hpp", "make_store")


# One repository's storage-class macro defined three ways, as Lua's `LUAI_FUNC` is: `static` for the one-file build,
# a hidden-visibility `extern` for GCC, `extern` otherwise. Rewritten in a fresh process under the hash seed it is run with.
_REWRITE_IN_A_FRESH_PROCESS = """
import sys
from pipeline.languages.cfamily_macros import macro_rewriter
headers = [b"#define LIB_FUNC static\\n", b'#define LIB_FUNC __attribute__((visibility("hidden"))) extern\\n',
           b"#define LIB_FUNC extern\\n"]
sys.stdout.write(macro_rewriter(headers)(b"LIB_FUNC int f(void) { return 0; }").decode())
"""


def test_a_specifier_macro_defined_several_ways_reads_the_same_in_every_process() -> None:
    """Only the specifiers that fit in the macro name's width are written back, so with `static` and `extern` both
    defined, which one is kept depends on the order the definitions are read in. That order must not be a set's, which
    Python randomizes per process: the same repository would build a function as `static` in one run and exported
    in the next."""
    runs = {
        seed: subprocess.run(
            [sys.executable, "-c", _REWRITE_IN_A_FRESH_PROCESS],
            env={**os.environ, "PYTHONHASHSEED": seed},
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("0", "1", "2", "3", "4", "5")
    }
    assert len(set(runs.values())) == 1, runs
    assert runs["0"].startswith(("static   int f", "extern   int f"))


def test_text_namespaces_survive_what_the_grammar_cannot_read() -> None:
    """Braces in comments, strings and characters do not count; an `#else` that repeats a `{` is skipped; an inline
    namespace adds no segment; `namespace a::b` adds two."""
    src = (
        b"namespace shop {\n// } not a brace\nconst char* s = \"}\"; char c = '}';\n"
        b"#if WIDE\nvoid f() {\n#else\nvoid f(int) {\n#endif\n}\n"
        b"inline namespace v2 { int g(); }\nnamespace a::b { int h(); }\n}\nint tail;\n"
    )
    spans = text_namespaces(src)
    assert namespace_at(spans, src.index(b"void f(int)")) == ("shop",)
    assert namespace_at(spans, src.index(b"int g")) == ("shop",)
    assert namespace_at(spans, src.index(b"int h")) == ("shop", "a", "b")
    assert namespace_at(spans, src.index(b"int tail")) == ()


def test_a_namespace_the_grammar_nests_inside_its_namesake_is_folded_back_by_the_text() -> None:
    """Recovery that misses `}  // namespace detail` nests the next `namespace detail {` inside it (fmt's format.h,
    gtest.h): the text shows them one after the other, so the doubled segment goes. The text adds what the tree lost,
    and a namespace really nested in its namesake stays."""
    assert better_namespace(("fmt", "detail", "detail"), ("fmt", "detail")) == ("fmt", "detail")
    assert better_namespace(("testing", "testing", "internal"), ("testing", "internal")) == ("testing", "internal")
    assert better_namespace(("fmt",), ("fmt", "detail")) == ("fmt", "detail")
    assert better_namespace(("a", "a"), ("a", "a")) == ("a", "a")


def test_a_body_the_grammar_cannot_read_ends_at_its_own_brace(graph) -> None:
    # `f(MACRO("=") " or ")` breaks the grammar's recovery: the body would run to the end of the file and swallow the
    # functions after it. It ends at the brace that closes it, and the rest is read again.
    assert _node(graph, "src/parser.c:forstat:Function").end_line == _line("src/parser.c", "check_match") + 1
    assert _node(graph, "src/parser.c:localstat:Function").metadata["static"] is True
    assert _node(graph, "src/parser.c:statement:Function").start_line == _line("src/parser.c", "int statement")


def test_macro_made_test_cases_are_named_by_their_arguments(graph) -> None:
    # `TEST(Suite, Name) { .. }` reads as a function `TEST` with no return type: googletest's macro makes the definition
    case = _node(graph, "tests/store_test.cc:Pricer.AppliesDiscounts:Function")
    assert case.metadata["macro_made"] == "TEST" and case.is_test is True
    assert not [i for i in graph.node_ids() if i.startswith("tests/store_test.cc:TEST")]


def test_an_all_caps_class_keeps_its_constructors(graph) -> None:
    # a constructor has no return type either, and a class may be named in capitals: it is still a constructor
    assert _node(graph, "tests/store_test.cc:DB::DB:Method")
    copy = _node(graph, "tests/store_test.cc:DB::DB#2:Method")
    assert copy.start_line == _line("tests/store_test.cc", "DB(const DB&)")


# -- files ---------------------------------------------------------------------------------------------------------------


def test_each_file_is_read_by_its_language(graph) -> None:
    langs = {n.file_path: n.metadata["language"] for n in graph.iter_nodes() if (n.metadata or {}).get("language") in ("c", "cpp")}
    assert langs["src/cart.h"] == "c" and langs["src/store.h"] == "cpp" and langs["src/cart.c"] == "c"


def _language(rel: str, has_c: bool, has_cpp: bool, src: bytes = b"") -> str | None:
    return source_language(rel, has_c, has_cpp, lambda: src)


def test_a_header_takes_the_language_of_a_single_language_repository() -> None:
    assert _language("a.h", True, False) == "c" and _language("a.h", False, True) == "cpp"
    assert _language("a.hpp", True, False) == "cpp" and _language("a.c", False, True) == "c"
    assert _language("a.py", True, True) is None


def test_in_a_mixed_repository_a_header_is_cpp_only_with_cpp_syntax_outside_its_cplusplus_branches() -> None:
    cplusplus_branch = b"#ifdef __cplusplus\n#include <cstring>\nusing namespace std;\n#else\n#include <string.h>\n#endif\n"
    assert _language("a.h", True, True, cplusplus_branch) == "c"
    assert _language("a.h", True, True, b"namespace shop {\nint f();\n}\n") == "cpp"


def test_test_files_are_found_by_directory_and_name(graph) -> None:
    assert _node(graph, "tests/cart_test.c:test_total:Function").is_test is True
    assert _node(graph, "src/cart.c:cart_total:Function").is_test is False
    assert is_test_path("test/util.c") and is_test_path("db/version_set_test.cc") and not is_test_path("src/testing.c")


def test_dead_code_judges_c_and_cpp_functions_but_not_macros(graph) -> None:
    """Calls are traced and roots modelled for both languages (cfamily_roots.py, cfamily_cpp_roots.py), so a function a
    default build compiles is judged: one under `#if defined(_WIN32)` is not. A macro is never judged: a macro use is
    not a CALLS edge. What C++ calls where no name is written (constructors, operators) is not judged either."""
    syms = [
        n
        for n in graph.iter_nodes()
        if (n.metadata or {}).get("language") in ("c", "cpp") and n.kind in (NodeKind.FUNCTION, NodeKind.METHOD)
    ]
    assert syms and all(n.metadata["calls_traced"] is True for n in syms)
    macros = [n for n in syms if n.metadata.get("macro")]
    assert macros and all("dead_status" not in n.metadata for n in macros)
    c_functions = [n for n in syms if n.metadata["language"] == "c" and not n.metadata.get("macro")]
    assert [n.metadata.get("cfg") for n in c_functions if "dead_status" not in n.metadata] == [["defined(_WIN32)"]]
    assert any("dead_status" in n.metadata for n in syms if n.metadata["language"] == "cpp")


def _imports(g) -> set[tuple[str, str]]:
    return {(e.source_id.split(":")[0], e.target_id) for e in g.get_edges(edge_type=EdgeType.IMPORTS)}


def test_an_include_imports_the_repository_file_it_lands_on(graph) -> None:
    assert ("src/cart.c", "src/cart.h:cart.h:File") in _imports(graph)
    assert ("tests/cart_test.c", "src/cart.h:cart.h:File") in _imports(graph)  # "../src/cart.h"
    assert ("src/store.cc", "src/store.h:store.h:File") in _imports(graph)


def test_a_standard_header_is_an_external_module_imported_by_its_language(graph) -> None:
    assert ("src/store.h", "<external>:string:ExternalModule") in _imports(graph)
    edge = next(e for e in graph.get_edges(edge_type=EdgeType.IMPORTS) if e.target_id == "<external>:string:ExternalModule")
    assert edge.metadata == {"language": "cpp", "path": "string", "line": _line("src/store.h", "#include <string>"), "angle": True}


def test_the_graph_passes_check(built) -> None:
    _repo_path, db, _g = built
    res = CliRunner().invoke(cli, ["check", "--db", str(db)])
    assert res.exit_code == 0, res.output


def test_grammar_missing_build_skips_c_and_cpp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from code_intel.graph_diff import load_graph

    monkeypatch.setattr(CPlugin, "available", lambda self: False)
    monkeypatch.setattr(CppPlugin, "available", lambda self: False)
    repo = _repo(tmp_path)
    db = tmp_path / "o" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--verbose"])
    assert res.exit_code == 0, res.output
    assert "Language c skipped" in res.output and "Language cpp skipped" in res.output
    g = load_graph(db.parent)
    assert not any((n.metadata or {}).get("language") in ("c", "cpp") for n in g.iter_nodes())
    assert "tools/report.py:report:Function" in g.node_ids()  # the rest of the repository is built


def test_namespace_scan_once_per_rewritten_cpp_file(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_cpp")
    pytest.importorskip("tree_sitter_c")
    repo = _repo(tmp_path)
    with (
        patch("pipeline.languages.cfamily_emit.text_namespaces", wraps=text_namespaces) as scan,
        patch("pipeline.languages.cfamily.Emitter", wraps=Emitter) as emit,
    ):
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(tmp_path / "out" / "graph.db")])
    assert result.exit_code == 0, result.output
    files = [call.args[2] for call in emit.call_args_list]
    assert any(f.language == "c" for f in files)
    cpp = [f for f in files if f.language == "cpp"]
    assert all(f.ns_spans is None for f in cpp)
    assert any(f.source != f.original for f in cpp)
    assert any(not text_namespaces(f.source) for f in cpp)
    assert [call.args[0] for call in scan.call_args_list] == [f.source for f in cpp]


def test_no_namespace_means_no_token_walk() -> None:
    with patch("pipeline.languages.cfamily_text._code_tokens", side_effect=AssertionError):
        assert text_namespaces(b"class Empty {};") == []


def test_namespace_recovery_ignores_fake_openings_and_keeps_anonymous_braces() -> None:
    src = rb"""
namespace outer {
    const char *s = "namespace fake {";
    auto raw = R"tag(" } namespace raw { { ")tag";
    /* namespace hidden { */
    namespace {
        namespace detail {
            void f() { FMT_TRY { work(); } FMT_CATCH(...) {} }
            class After {};
        }
    }
    int still_outer;
}
int outside;
"""
    spans = text_namespaces(src)
    assert [names for _, _, names in spans] == [("detail",), (), ("outer",)]
    assert namespace_at(spans, src.index(b"class After")) == ("outer", "detail")
    assert namespace_at(spans, src.index(b"int still_outer")) == ("outer",)
    assert namespace_at(spans, src.index(b"int outside")) == ()


def test_class_and_emitter_restore_a_namespace_after_fmt_try() -> None:
    pytest.importorskip("tree_sitter_cpp")
    src = b"namespace fmt { void f() { FMT_TRY { work(); } FMT_CATCH(...) {} } class After {}; }"
    tree = CppPlugin()._grammar.parse(src)
    file = ParsedFile("a.cc", "a.cc", "cpp", src, tree, "a.cc:File", False)
    classes = ClassIndex()
    collect_classes(file, classes)
    assert classes.classes == {"fmt::After"}
    after = tree.root_node.descendant_for_byte_range(src.index(b"After"), src.index(b"After") + 5)
    emitter = Emitter(None, None, file, classes)
    assert emitter._in_text_namespace(after, Scope()).namespace == ("fmt",)
    assert file.ns_spans is None

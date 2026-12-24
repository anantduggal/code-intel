"""C and C++ functions that a language's runtime finds by name in the library it loads: no code of the project calls them."""

from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_c")
pytest.importorskip("tree_sitter_cpp")

MODULE = """
#include <Python.h>
static PyObject *total(PyObject *self, PyObject *args) { return helper(args); }
static PyObject *left_over(PyObject *self, PyObject *args) { return 0; }
static PyMethodDef METHODS[] = {{"total", total, METH_VARARGS, 0}, {0}};
static struct PyModuleDef MODULE = {PyModuleDef_HEAD_INIT, "cart", 0, -1, METHODS};
PyMODINIT_FUNC PyInit_cart(void) { return started(PyModule_Create(&MODULE)); }
"""
HELPERS = "static void *helper(void *x) { return x; }\nstatic void *started(void *x) { return x; }\n"


def _verdicts(root: Path, file: str, code: str) -> dict[str, str | None]:
    nodes = build_graph(root, {file: code}).iter_nodes()
    return {n.name: (n.metadata or {}).get("dead_status") for n in nodes if n.kind.value == "Function"}


@pytest.mark.parametrize("file", ["cart.c", "cart.cpp"])
def test_an_extension_module_is_alive_from_its_start(tmp_path: Path, file: str) -> None:
    found = _verdicts(tmp_path, file, HELPERS + MODULE)
    assert {name for name, status in found.items() if status == "dead"} == {"left_over"}


@pytest.mark.parametrize(
    ("file", "written"),
    [
        ("a.c", "PyMODINIT_FUNC\nPyInit_cart(void)\n{ return 0; }"),
        ("a.cpp", 'extern "C" {\nPyMODINIT_FUNC PyInit_cart(void) { return 0; }\n}'),
        ("a.c", '__attribute__((visibility("default"))) PyObject *PyInit_cart(void) { return 0; }'),
        ("a.c", "PyMODINIT_FUNC PyInitU_caf_dma(void) { return 0; }"),
        ("a.c", "PyMODEXPORT_FUNC PyModExport_cart(void) { return 0; }"),
        ("a.c", "JNIEXPORT jint JNICALL Java_shop_Cart_total(JNIEnv *env, jobject self) { return 0; }"),
        ("a.cpp", 'extern "C" JNIEXPORT jint JNICALL\nJava_shop_Cart_total(JNIEnv *env, jobject self) { return 0; }'),
        ("a.c", "JNIEXPORT jint JNICALL JNI_OnLoad(JavaVM *vm, void *reserved) { return 0; }"),
        ("a.c", "void JNI_OnUnload(JavaVM *vm, void *reserved) {}"),
    ],
)
def test_what_a_runtime_looks_up_is_in_use(tmp_path: Path, file: str, written: str) -> None:
    found = _verdicts(tmp_path, file, f"#include <host.h>\n{written}\n")
    assert list(found.values()) == ["alive"], found


@pytest.mark.parametrize(
    "written", ["static void *PyInit_cart(void)", "void *PyInit(void)", "void *my_PyInit_cart(void)", "int Javascript(void)"]
)
def test_what_no_runtime_can_find_is_dead(tmp_path: Path, written: str) -> None:
    assert list(_verdicts(tmp_path, "a.c", f"{written} {{ return 0; }}\n").values()) == ["dead"]


def test_a_method_is_not_found_by_such_a_name(tmp_path: Path) -> None:
    nodes = build_graph(tmp_path, {"a.cpp": "struct Shop {\n  void Java_run() {}\n  void PyInit_cart() {}\n};\n"}).iter_nodes()
    assert [(n.metadata or {}).get("dead_status") for n in nodes if n.kind.value == "Method"] == ["dead", "dead"]


def test_a_c_name_is_found_from_every_namespace(tmp_path: Path) -> None:
    """clang and GCC export ``extern "C"`` names from a namespace without a name, too, and Python imports such a module."""
    code = """
        namespace { extern "C" void *PyInit_a() { return 0; } }
        namespace shop { extern "C" { void *PyInit_b() { return 0; } } }
        namespace { PyMODINIT_FUNC PyInit_c() { return 0; } }
    """
    assert _verdicts(tmp_path, "a.cpp", code) == {"PyInit_a": "alive", "PyInit_b": "alive", "PyInit_c": "alive"}

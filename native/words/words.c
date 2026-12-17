#define PY_SSIZE_T_CLEAN
#include <Python.h>

// Python's Unicode regex \w accepts alphanumerics plus underscore.
static inline int is_word(Py_UCS4 ch) {
    return ch == '_' || (ch < 128 ? Py_ISALNUM(ch) != 0 : Py_UNICODE_ISALNUM(ch));
}

static int append_word(PyObject *tokens, PyObject *text, Py_ssize_t start,
                       Py_ssize_t end, PyObject *split) {
    PyObject *word = PyUnicode_Substring(text, start, end);
    if (!word) return -1;
    PyObject *parts = PyObject_CallOneArg(split, word);
    Py_DECREF(word);
    if (!parts) return -1;
    if (!PyTuple_Check(parts)) {
        Py_DECREF(parts);
        PyErr_SetString(PyExc_TypeError, "identifier splitter must return a tuple");
        return -1;
    }
    for (Py_ssize_t i = 0; i < PyTuple_GET_SIZE(parts); i++) {
        if (PyList_Append(tokens, PyTuple_GET_ITEM(parts, i)) < 0) {
            Py_DECREF(parts);
            return -1;
        }
    }
    Py_DECREF(parts);
    return 0;
}

static PyObject *scan(PyObject *self, PyObject *args) {
    PyObject *text, *cached, *uncached;
    Py_ssize_t limit;
    if (!PyArg_ParseTuple(args, "UOOn:scan", &text, &cached, &uncached, &limit))
        return NULL;
    PyObject *tokens = PyList_New(0);
    if (!tokens) return NULL;
    const Py_ssize_t length = PyUnicode_GET_LENGTH(text);
    const int kind = PyUnicode_KIND(text);
    const void *data = PyUnicode_DATA(text);
    Py_ssize_t i = 0;
    while (i < length) {
        const Py_ssize_t start = i;
        i++;
        if (!is_word(PyUnicode_READ(kind, data, start))) continue;
        while (i < length && is_word(PyUnicode_READ(kind, data, i))) i++;
        PyObject *split = i - start <= limit ? cached : uncached;
        if (append_word(tokens, text, start, i, split) < 0) {
            Py_DECREF(tokens);
            return NULL;
        }
    }
    return tokens;
}

static PyMethodDef methods[] = {
    {"scan", scan, METH_VARARGS, "Expand words in order without a temporary split list."},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT, "_code_intel_words", NULL, -1, methods
};

PyMODINIT_FUNC PyInit__code_intel_words(void) {
    return PyModule_Create(&module);
}

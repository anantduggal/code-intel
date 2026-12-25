"""The changed call, the raising site and a silent handler must all be present."""

from __future__ import annotations

from code_intel.review.engine import review

RAISE = "def decode(raw):\n    if not raw:\n        raise ValueError('empty')\n    return raw\n"


SILENT = "except Exception:\n        pass"


def _flows(git_repo, cases):
    """One review of all *cases* (the handler, the function called, the call before and after), each in a package of its own."""
    repo = git_repo("reader")
    for side in (2, 3):
        for n, case in enumerate(cases):
            repo.write(f"reader_{n}/__init__.py", "")
            repo.write(f"reader_{n}/decoder.py", case[1])
            prefix = f"from reader_{n}.decoder import decode\n\ndef read(raw):\n    try:\n        return "
            repo.write(f"reader_{n}/api.py", prefix + case[side] + "\n    " + case[0] + "\n")
        repo.commit("update reader")
    found = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "swallowed-exception"]
    told = [[f for f in found if f.path.startswith(f"reader_{n}/")] for n in range(len(cases))]
    assert sum(map(len, told)) == len(found)  # none stands outside of the cases
    return told


def _flow(git_repo, handler, *, callee=RAISE):
    return _flows(git_repo, [(handler, callee, "raw", "decode(raw)")])[0]


HANDLES = "def decode(raw):\n    try:\n        return parse_value(raw)\n    except ValueError:\n        return raw\n\n"
#: The handler, the function called, the call before and after: nothing is lost in silence.
NOTHING_LOST = [
    *(
        (handler, RAISE, "raw", "decode(raw)")
        for handler in (
            "except ValueError:\n        pass",
            "except Exception:\n        raise",
            "except Exception:\n        print('failed')",
            "except ValueError:\n        raise\n    except Exception:\n        pass",
            "except Exception:\n        return 'fallback'",
        )
    ),
    *(
        (SILENT, callee, "raw", "decode(raw)")
        for callee in (
            "def decode(raw):\n    return raw\n",
            "def decode(raw):\n    raise SystemExit()\n",
            "def decode(raw):\n    def inner():\n        raise LookupError()\n    return inner\n",
            "def decode(raw):\n    try:\n        raise ValueError()\n    except ValueError:\n        return None\n",
            "async def decode(raw):\n    raise ValueError()\n",
            "def decode(raw):\n    yield raw\n    raise ValueError()\n",
            HANDLES + "def parse_value(raw):\n    raise ValueError()\n",  # a wrapper that handles it
        )
    ),
    (SILENT, RAISE, "decode( raw )", "decode(raw)"),  # the call was there
]


def test_a_new_call_into_a_silent_handler_is_told_and_nothing_else(git_repo):
    handlers = [SILENT, "except:\n        return None", "except BaseException:\n        return"]
    found = _flows(git_repo, [(handler, RAISE, "raw", "decode(raw)") for handler in handlers] + NOTHING_LOST)
    for [f] in found[: len(handlers)]:
        assert [(e.path.partition("/")[2], e.line) for e in f.evidence] == [("api.py", 5), ("decoder.py", 3), ("api.py", 6)]
        assert "ValueError" in f.title and "cross-file" in f.tags
    assert [case for case, told in zip(NOTHING_LOST, found[len(handlers) :], strict=True) if told] == []


def test_exception_through_a_wrapper_cites_both_calls_and_the_source(git_repo):
    wrapper = "def decode(raw):\n    return parse_value(raw)\n\ndef parse_value(raw):\n    raise ValueError()\n"
    [f] = _flow(git_repo, SILENT, callee=wrapper)
    assert [(e.fact, e.line) for e in f.evidence] == [("CALLS", 5), ("CALLS", 2), ("raise", 5), ("except", 6)]


def test_local_exception_type_is_compared_using_its_base(git_repo):
    code = "class BadData(ValueError):\n    pass\n\ndef decode(raw):\n    raise BadData()\n"
    [f] = _flow(git_repo, SILENT, callee=code)
    assert "BadData" in f.title

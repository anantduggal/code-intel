"""The changed call, the raising site and a silent handler must all be present."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review

RAISE = "def decode(raw):\n    if not raw:\n        raise ValueError('empty')\n    return raw\n"


def _flow(git_repo, handler, *, callee=RAISE, before="raw", after="decode(raw)"):
    repo = git_repo("reader")
    repo.write("reader/__init__.py", "")
    repo.write("reader/decoder.py", callee)
    prefix = "from reader.decoder import decode\n\ndef read(raw):\n    try:\n        return "
    for expr in [before, after]:
        repo.write("reader/api.py", prefix + expr + "\n    " + handler + "\n")
        repo.commit("update reader")
    report = review(repo.path, "HEAD~1..HEAD")
    return [f for f in report.findings if f.rule == "swallowed-exception"]


@pytest.mark.parametrize(
    "handler", ["except Exception:\n        pass", "except:\n        return None", "except BaseException:\n        return"]
)
def test_new_call_into_silent_handler(git_repo, handler):
    [f] = _flow(git_repo, handler)
    assert [(e.path, e.line) for e in f.evidence] == [("reader/api.py", 5), ("reader/decoder.py", 3), ("reader/api.py", 6)]
    assert "ValueError" in f.title and "cross-file" in f.tags


@pytest.mark.parametrize(
    "handler",
    [
        "except ValueError:\n        pass",
        "except Exception:\n        raise",
        "except Exception:\n        print('failed')",
        "except ValueError:\n        raise\n    except Exception:\n        pass",
        "except Exception:\n        return 'fallback'",
    ],
)
def test_specific_or_visible_handler_is_not_a_silent_broad_catch(git_repo, handler):
    assert not _flow(git_repo, handler)


@pytest.mark.parametrize(
    "callee",
    [
        "def decode(raw):\n    return raw\n",
        "def decode(raw):\n    raise SystemExit()\n",
        "def decode(raw):\n    def inner():\n        raise LookupError()\n    return inner\n",
        "def decode(raw):\n    try:\n        raise ValueError()\n    except ValueError:\n        return None\n",
        "async def decode(raw):\n    raise ValueError()\n",
        "def decode(raw):\n    yield raw\n    raise ValueError()\n",
    ],
)
def test_no_propagating_raise_at_call_time(git_repo, callee):
    assert not _flow(git_repo, "except Exception:\n        pass", callee=callee)


def test_existing_edge_is_not_a_new_call(git_repo):
    assert not _flow(git_repo, "except Exception:\n        pass", before="decode( raw )")


def test_exception_through_a_wrapper_cites_both_calls_and_the_source(git_repo):
    wrapper = "def decode(raw):\n    return parse_value(raw)\n\ndef parse_value(raw):\n    raise ValueError()\n"
    [f] = _flow(git_repo, "except Exception:\n        pass", callee=wrapper)
    assert [(e.fact, e.line) for e in f.evidence] == [("CALLS", 5), ("CALLS", 2), ("raise", 5), ("except", 6)]


def test_a_wrapper_that_handles_the_error_stops_the_trace(git_repo):
    wrapper = "def decode(raw):\n    try:\n        return parse_value(raw)\n    except ValueError:\n        return raw\n\ndef parse_value(raw):\n    raise ValueError()\n"
    assert not _flow(git_repo, "except Exception:\n        pass", callee=wrapper)


def test_local_exception_type_is_compared_using_its_base(git_repo):
    code = "class BadData(ValueError):\n    pass\n\ndef decode(raw):\n    raise BadData()\n"
    [f] = _flow(git_repo, "except Exception:\n        pass", callee=code)
    assert "BadData" in f.title

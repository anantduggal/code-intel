"""Review planning uses one wall clock. No sleeps or live models."""

from __future__ import annotations

import pytest

from code_intel.review import latency


def test_overlap_joins_in_input_order_and_propagates_failure():
    from threading import Barrier

    gate = Barrier(2, timeout=60)

    def work(value):
        gate.wait()
        return value

    assert latency.together(lambda: work("left"), lambda: work("right")) == ("left", "right")
    with pytest.raises(ZeroDivisionError):
        latency.together(lambda: 1, lambda: 1 / 0)


@pytest.mark.parametrize("broken", [True, False])
def test_parallel_checks_match_serial_and_one_model_receives_the_same_facts(git_repo, broken):
    from code_intel.review import engine, llm

    repo = git_repo("catalog")
    repo.write("prices.py", "def price(amount):\n    return amount\n")
    repo.write("orders.py", "from prices import price\n\ndef total():\n    return price(amount=5)\n")
    repo.commit("catalog")
    parameter = "value" if broken else "amount"
    repo.write("prices.py", f"def price({parameter}):\n    return {parameter} + 1\n")
    repo.commit("adjust price")
    serial = engine.review(repo.path, "HEAD~1..HEAD", checks=list(engine.DEFAULT_CHECKS))
    report = engine.review(repo.path, "HEAD~1..HEAD")
    assert report.findings == serial.findings
    assert bool(report.findings) == broken
    diff = llm.diff_text(repo.path, serial.base_sha, serial.head_sha)
    expected = llm.build_prompt(
        diff,
        llm.pack_context(serial, serial.context),
        instructions=llm.issues_prompt(10),
        depends=llm._depends(repo.path, serial, diff),
        flags=llm.review_context_block(serial)[0],
    )
    sent = []

    def complete(prompt, model):
        sent.append(prompt)
        return '{"issues": []}'

    assert not llm.issues_pass(repo.path, report, complete).issues
    assert sent == [expected]
    assert report.findings == serial.findings
    assert {"model_s", "prompt_s"} <= report.stats["timings"].keys()


@pytest.mark.parametrize("truncated", [False, True])
def test_stream_respects_output_cap_and_rejects_truncated_json(monkeypatch, truncated):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from code_intel import extras
    from code_intel.review.backend import api_complete
    from code_intel.review.price import Use

    def stream(**kwargs):
        assert kwargs["max_tokens"] == 8000
        assert kwargs["messages"] == [{"role": "user", "content": "prompt"}]
        usage = {"input_tokens": 10, "cache_creation_input_tokens": None, "cache_read_input_tokens": 4, "output_tokens": 2}
        message = SimpleNamespace(
            stop_reason="max_tokens" if truncated else "end_turn",
            content=[SimpleNamespace(text="ok")],
            usage=SimpleNamespace(model_dump=lambda: usage),
        )
        return nullcontext(SimpleNamespace(get_final_message=lambda: message))

    client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
    sdk = SimpleNamespace(Anthropic=lambda: nullcontext(client))
    monkeypatch.setattr(extras, "require", lambda *_: sdk)
    if truncated:
        with pytest.raises(RuntimeError, match="token limit"):
            api_complete("prompt", "model")
    else:
        answer = api_complete("prompt", "model")
        assert answer == "ok" and answer.use == Use("model", input=14, cached=4, written=0, output=2)  # type: ignore[attr-defined]


def test_both_history_rules_overlap_later_config_checks_and_preserve_order(git_repo, monkeypatch):
    from threading import Barrier, get_ident

    from code_intel.qa import history
    from code_intel.review import config_keys, engine, fix_history
    from code_intel.review.checks import Index

    repo = git_repo("discount")
    original = (
        "def price(total, percent):\n"
        "    rate_from_percent = percent / 100.0\n"
        "    total = total - total * rate_from_percent\n"
        "    return total * (1 - percent / 100.0)\n"
    )
    repo.write("pricing.py", original)
    repo.commit("Apply the rate")
    repo.write("pricing.py", "def price(total, percent):\n    return round(total * (1 - percent / 100.0), 2)\n")
    repo.write("tests/test_price.py", "from pricing import price\n\ndef test_price():\n    assert price(100, 5) == 95\n")
    repo.commit("Fix double discount on carts")
    repo.write("pricing.py", original)
    repo.commit("Simplify the discount")

    serial = engine.review(repo.path, "HEAD~1..HEAD", checks=list(engine.DEFAULT_CHECKS))
    expected = [f for f in serial.findings if f.rule in (history.RULE, fix_history.RULE)]
    assert [f.rule for f in expected] == [history.RULE, fix_history.RULE]
    assert expected[0].tests

    gate = Barrier(2, timeout=10)
    caller = get_ident()
    workers = []

    def synchronized(fn):
        def read(*args):
            workers.append(get_ident())
            gate.wait()
            return fn(*args)

        return read

    sites = config_keys.find_sites

    def config(*args):
        assert get_ident() == caller
        gate.wait()
        gate.wait()
        return sites(*args)

    reaching = Index.tests_reaching

    def on_caller(*args, **kwargs):
        assert get_ident() == caller
        return reaching(*args, **kwargs)

    monkeypatch.setattr(history, "_only_reformats", synchronized(history._only_reformats))
    monkeypatch.setattr(fix_history, "_candidates", synchronized(fix_history._candidates))
    monkeypatch.setattr(config_keys, "find_sites", config)
    monkeypatch.setattr(Index, "tests_reaching", on_caller)
    report = engine.review(repo.path, "HEAD~1..HEAD")
    assert len(workers) == 2 and workers[0] == workers[1] != caller
    assert report.findings == serial.findings
    assert report.tests_to_run == serial.tests_to_run

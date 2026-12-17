"""Review planning uses one wall clock. No sleeps or live models."""

from __future__ import annotations

import pytest

from code_intel.review import latency


def test_overlap_joins_in_input_order_and_propagates_failure():
    from threading import Barrier

    gate = Barrier(2, timeout=5)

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
        diff, llm.pack_context(serial, serial.context), instructions=llm.issues_prompt(10), depends=llm._depends(repo.path, serial, diff)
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

    def stream(**kwargs):
        assert kwargs["max_tokens"] == 8000
        assert kwargs["messages"] == [{"role": "user", "content": "prompt"}]
        message = SimpleNamespace(stop_reason="max_tokens" if truncated else "end_turn", content=[SimpleNamespace(text="ok")])
        return nullcontext(SimpleNamespace(get_final_message=lambda: message))

    client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
    sdk = SimpleNamespace(Anthropic=lambda: nullcontext(client))
    monkeypatch.setattr(extras, "require", lambda *_: sdk)
    if truncated:
        with pytest.raises(RuntimeError, match="token limit"):
            api_complete("prompt", "model")
    else:
        assert api_complete("prompt", "model") == "ok"

"""End to end: a fake pull_request event against a local two-commit repo, a mock GitHub API, one sticky comment.

The repo is real (git, a real graph built at the head); only GitHub is simulated (httpx.MockTransport), so the
test covers event parsing -> merge-base diff -> report -> markdown -> create, then edit in place on the next push.
"""

from __future__ import annotations

import gc
import json
import shlex
import subprocess
import sys
import weakref
from collections.abc import Mapping

import httpx
import pytest
from click.testing import CliRunner

from code_intel.advanced.graphview import MemoryView, StoreView
from code_intel.cli import cli
from code_intel.db import GraphStore
from code_intel.pr import commands
from code_intel.pr.diff import DiffError
from code_intel.pr.markdown import MARKER
from code_intel.pr.report import build_report
from code_intel.review import findings
from code_intel.tests.graph_fixture import build_python_graph, write_repo
from code_intel.tests.review_fixture import build_head_db, git, load_graph_db, make_shop_pr_repo


def test_suggested_python_files_collect_at_the_report_head(tmp_path):
    root = tmp_path / "repo"
    base = {
        "pytest.ini": "[pytest]\npython_functions = verify_*\n",
        "shop.py": "RATE = 1\n\ndef price():\n    return 1\n",
        "test_script.py": "from shop import price\n\ndef test_cli():\n    return price()\n",
        "test_field.py": "from shop import RATE\n\ndef show():\n    return RATE\n",
        "test_edited_script.py": "def main():\n    return 1\n",
        "test_fixture.py": "import pytest\n\n@pytest.fixture\ndef verify_fixture():\n    return 1\n",
        "test_reached.py": "from shop import price\n\ndef verify_price():\n    assert price() > 0\n",
        "cases.py": "def verify_shared():\n    assert True\n",
        "test_imported.py": "from cases import verify_shared\n",
        "inherited_cases.py": (
            "class Shared:\n    def verify_inherited(self):\n        assert True\n\n"
            "class WithConstructor(Shared):\n    def __init__(self):\n        pass\n\n"
            "class Mask:\n    verify_inherited = None\n"
        ),
        "test_inherited.py": "from inherited_cases import Mask, Shared\n\nclass TestInvoice(Shared, Mask):\n    pass\n",
        "test_dynamic.py": (
            "from shop import price\n\nif __name__ == '__main__':\n    pass\nelse:\n    def verify_dynamic():\n        assert price() > 0\n"
        ),
        "test_base_masked.py": "from inherited_cases import Mask, Shared\n\nclass TestBaseMasked(Mask, Shared):\n    pass\n",
        "test_masked.py": "from inherited_cases import Shared\n\nclass TestMasked(Shared):\n    verify_inherited = None\n",
        "test_constructor.py": "from inherited_cases import WithConstructor\n\nclass TestConstructor(WithConstructor):\n    pass\n",
    }
    write_repo(root, base)
    git(root, "commit", "-qm", "base")
    head = {
        "shop.py": base["shop.py"].replace("1", "2"),
        "test_edited_script.py": base["test_edited_script.py"].replace("1", "2"),
        "test_fixture.py": base["test_fixture.py"].replace("return 1", "return 2"),
        "test_imported.py": base["test_imported.py"] + "\n# run the shared test here\n",
        **{
            path: base[path] + "\n# changed\n"
            for path in ("test_inherited.py", "test_masked.py", "test_base_masked.py", "test_constructor.py")
        },
    }
    graph = build_python_graph(root, head)
    git(root, "commit", "-qam", "head")
    db = load_graph_db(graph, tmp_path / "graph.db")
    ident = "test_base_masked.py:TestBaseMasked:Class"
    ordered = [("inherited_cases.py:Mask:Class", 0), ("inherited_cases.py:Shared:Class", 1)]
    assert list(MemoryView(graph).base_positions(ident).items()) == ordered
    with GraphStore(db) as store:
        store.init_db(read_only=True)
        assert list(StoreView(store).base_positions(ident).items()) == ordered
    runner = CliRunner()
    args = ["diff-impact", "HEAD^..HEAD", "--repo", str(root), "--db", str(db), "--json"]
    result = runner.invoke(cli, args)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert set(report["tests"]) == {"test_reached.py", "test_imported.py", "test_inherited.py", "test_dynamic.py"}
    [command] = report["test_commands"]["run"]
    python, module_option, runner_name, *files = shlex.split(command)
    assert (python, module_option, runner_name) == ("python", "-m", "pytest")
    pytest_command = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", *files]
    collected = subprocess.check_output([*pytest_command, "--collect-only"], cwd=root, text=True)
    assert "test_reached.py::verify_price" in collected and "test_imported.py::verify_shared" in collected
    assert "test_inherited.py::TestInvoice::verify_inherited" in collected
    assert "test_dynamic.py::verify_dynamic" in collected
    subprocess.run(pytest_command, cwd=root, check=True)

    (root / "pytest.ini").write_text("[pytest]\npython_functions = test_*\n")
    dirty = runner.invoke(cli, args)
    assert dirty.exit_code == 0, dirty.output
    assert json.loads(dirty.stdout)["test_commands"] == report["test_commands"]


def test_suggested_tests_reach_an_inherited_case_when_only_its_callee_changes(tmp_path):
    root = tmp_path / "repo"
    base = {
        "shop.py": "def total():\n    return 1\n",
        "shared.py": "from shop import total\n\nclass Shared:\n    def test_works(self):\n        assert total() > 0\n",
        "test_invoice.py": "from shared import Shared\n\nclass TestInvoice(Shared):\n    pass\n",
        "test_masked.py": "from shared import Shared\n\nclass TestMasked(Shared):\n    test_works = None\n",
    }
    write_repo(root, base)
    git(root, "commit", "-qm", "base")
    graph = build_python_graph(root, {"shop.py": "def total():\n    return 2\n"})
    git(root, "commit", "-qam", "head")
    db = load_graph_db(graph, tmp_path / "graph.db")
    result = CliRunner().invoke(cli, ["diff-impact", "HEAD^..HEAD", "--repo", str(root), "--db", str(db), "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["tests"] == ["test_invoice.py"]
    assert report["test_commands"]["run"] == ["python -m pytest test_invoice.py"]
    pytest = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_invoice.py"]
    assert "test_invoice.py::TestInvoice::test_works" in subprocess.check_output([*pytest, "--collect-only"], cwd=root, text=True)
    subprocess.run(pytest, cwd=root, check=True)


def test_reached_python_files_follow_pytest_file_patterns(tmp_path):
    root = tmp_path / "repo"
    source = "from shop import total\n\nif total():\n    def test_total():\n        assert total() > 0\n"
    base = {
        "pytest.ini": "[pytest]\npython_files = check_*.py\n",
        "shop.py": "def total():\n    return 1\n",
        "check_price.py": source,
        "tests/conftest.py": "from shop import total\n\nif total():\n    pass\n",
        "tests/test_helper.py": source,
    }
    write_repo(root, base)
    git(root, "commit", "-qm", "base")
    graph = build_python_graph(root, {"shop.py": "def total():\n    return 2\n"})
    git(root, "commit", "-qam", "head")
    db = load_graph_db(graph, tmp_path / "graph.db")
    result = CliRunner().invoke(cli, ["diff-impact", "HEAD^..HEAD", "--repo", str(root), "--db", str(db), "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["tests"] == ["check_price.py"]
    assert report["test_commands"]["run"] == ["python -m pytest check_price.py"]
    pytest = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    assert "check_price.py::test_total" in subprocess.check_output([*pytest, "--collect-only"], cwd=root, text=True)


class FakeGitHub:
    """Issue comments for one repository, enough for list / create / edit."""

    def __init__(self, repo: str = "octo/shop", status: int | None = None) -> None:
        self.repo, self.status = repo, status
        self.comments: list[dict] = [{"id": 1, "node_id": "C1", "body": "LGTM from a human"}]
        self.ours: set[str] = set()  # node ids
        self.tells_nothing: httpx.Response | None = None  # instead of who wrote a comment
        self.requests: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        assert request.headers["authorization"] == "Bearer t0ken"
        if self.status:
            return httpx.Response(self.status, json={"message": "Resource not accessible by integration"})
        base = f"/repos/{self.repo}/issues"
        if request.method == "GET" and request.url.path == f"{base}/7/comments":
            page = int(request.url.params.get("page", "1"))
            return httpx.Response(200, json=self.comments if page == 1 else [])
        if request.url.path == "/graphql" and "viewerDidAuthor" in (asked := json.loads(request.content))["query"]:
            if self.tells_nothing is not None:
                return self.tells_nothing
            return httpx.Response(200, json={"data": {"node": {"viewerDidAuthor": asked["variables"]["id"] in self.ours}}})
        if request.method == "POST" and request.url.path == f"{base}/7/comments":
            self.ours.add(node := f"C{100 + len(self.comments)}")
            c = {
                "id": 100 + len(self.comments),
                "node_id": node,
                "body": json.loads(request.content)["body"],
                "html_url": f"https://github.test/{self.repo}/pull/7#c{100 + len(self.comments)}",
            }
            self.comments.append(c)
            return httpx.Response(201, json=c)
        if request.method == "PATCH" and request.url.path.startswith(f"{base}/comments/"):
            cid = int(request.url.path.rsplit("/", 1)[1])
            c = next(c for c in self.comments if c["id"] == cid)
            c["body"] = json.loads(request.content)["body"]
            return httpx.Response(200, json=c)
        return httpx.Response(404, json={"message": f"unexpected {request.method} {request.url.path}"})


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    root = make_shop_pr_repo(tmp_path_factory.mktemp("prshop") / "repo")
    db = build_head_db(root, tmp_path_factory.mktemp("prdb"))
    return root, db


def write_event(tmp_path, root, *, head_repo: str = "octo/shop"):
    event = {
        "action": "synchronize",
        "number": 7,
        "pull_request": {
            "number": 7,
            "base": {"sha": git(root, "rev-parse", "main").strip(), "ref": "main", "repo": {"full_name": "octo/shop"}},
            "head": {"sha": git(root, "rev-parse", "HEAD").strip(), "ref": "feature", "repo": {"full_name": head_repo}},
        },
        "repository": {"full_name": "octo/shop", "default_branch": "main"},
    }
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event))
    return path


def invoke_pr(shop, event, fake: FakeGitHub | None, monkeypatch, *extra: str, env: dict | None = None):
    root, db = shop
    if fake is not None:
        monkeypatch.setattr("code_intel.pr.commands._transport", lambda: httpx.MockTransport(fake.handler))
    else:

        def _no_network():
            raise AssertionError("a dry run must not reach GitHub")

        monkeypatch.setattr("code_intel.pr.commands._transport", _no_network)
    return CliRunner().invoke(
        cli,
        ["pr", "--event", str(event), "--db", str(db), "--repo", str(root), *extra],
        env={"GITHUB_TOKEN": "t0ken", "GITHUB_API_URL": "https://api.github.test", "GITHUB_STEP_SUMMARY": "", **(env or {})},
        catch_exceptions=False,
    )


def test_pr_posts_one_sticky_comment_and_updates_it_in_place(shop, tmp_path, monkeypatch):
    event = write_event(tmp_path, shop[0])
    fake = FakeGitHub()
    first = invoke_pr(shop, event, fake, monkeypatch, "--post")
    assert first.exit_code == 0, first.output
    assert "created comment" in first.output
    ours = [c for c in fake.comments if MARKER in c["body"]]
    assert len(ours) == 1
    body = ours[0]["body"]
    for section in ("Callers outside the diff", "Changed symbols", "Dead code in this diff", "Suggested tests"):
        assert section in body, section
    assert "`cart_total`" in body and "`legacy_discount`" in body and "tests/test_cart.py" in body
    head = git(shop[0], "rev-parse", "HEAD").strip()
    assert f"https://github.com/octo/shop/blob/{head}/shop/cart.py#L" in body  # links to the head commit

    second = invoke_pr(shop, event, fake, monkeypatch, "--post", "--note", "incremental build in 3 s")
    assert second.exit_code == 0, second.output
    assert "updated comment" in second.output
    ours = [c for c in fake.comments if MARKER in c["body"]]
    assert len(ours) == 1 and "incremental build in 3 s" in ours[0]["body"]
    assert ("PATCH", f"/repos/octo/shop/issues/comments/{ours[0]['id']}") in fake.requests
    assert fake.comments[0]["body"] == "LGTM from a human"  # other comments untouched


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError,
        httpx.ReadTimeout,
        httpx.RemoteProtocolError,
        httpx.Response(200, text="<html>Unavailable</html>"),
        httpx.Response(200, json=[None]),
        httpx.Response(502, text="Bad Gateway"),
        httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}),
        httpx.Response(403, headers={"Retry-After": "60"}),
        httpx.Response(429),
    ],
    ids=["refused", "silent", "cut", "invalid-json", "invalid-list", "gateway", "quota", "retry-after", "too-many"],
)
def test_a_failed_comment_lookup_keeps_the_finished_report(shop, tmp_path, monkeypatch, failure):
    event = write_event(tmp_path, shop[0])
    out, summary = tmp_path / "comment.md", tmp_path / "summary.md"
    fake = FakeGitHub()
    requests, closed = [], []

    def unavailable(request):
        requests.append(request.method)
        if isinstance(failure, httpx.Response):
            return failure
        raise failure("connection lost", request=request)

    monkeypatch.setattr(fake, "handler", unavailable)
    monkeypatch.setattr(httpx.MockTransport, "close", lambda self: closed.append(self))
    result = invoke_pr(shop, event, fake, monkeypatch, "--post", "--output", str(out), env={"GITHUB_STEP_SUMMARY": str(summary)})
    body = out.read_text()
    assert MARKER in body and "Changed symbols" in body and "`legacy_discount`" in body
    assert "previous" in body.lower()
    assert summary.read_text() == body.replace(MARKER, "") + "\n"
    assert result.exit_code == 1 and "GitHub" in result.stderr, result.output
    assert requests == ["GET"]
    assert len(closed) == 1


def test_a_lost_reply_to_a_create_leaves_one_comment_on_the_next_push(shop, tmp_path, monkeypatch):
    event = write_event(tmp_path, shop[0])
    out = tmp_path / "comment.md"
    fake = FakeGitHub()
    accept = fake.handler

    def lose_reply(request):
        response = accept(request)
        if request.method == "POST":
            raise httpx.RemoteProtocolError("response ended early", request=request)
        return response

    with monkeypatch.context() as patch:
        patch.setattr(fake, "handler", lose_reply)
        result = invoke_pr(shop, event, fake, patch, "--post", "--output", str(out))
    assert result.exit_code == 1 and "GitHub" in result.stderr, result.output
    assert fake.comments[-1]["body"] == out.read_text()
    again = invoke_pr(shop, event, fake, monkeypatch, "--post", "--note", "new build")
    assert again.exit_code == 0 and "updated comment" in again.output, again.output
    assert "new build" in fake.comments[-1]["body"]
    assert fake.requests.count(("POST", "/repos/octo/shop/issues/7/comments")) == 1
    assert len(fake.ours) == 1


def test_a_comment_of_somebody_else_with_our_marker_in_it_is_left_alone(shop, tmp_path, monkeypatch):
    event = write_event(tmp_path, shop[0])
    fake = FakeGitHub()
    fake.comments.append({"id": 2, "node_id": "C2", "body": f"{MARKER} what does this line do?"})
    for said in ("created comment", "updated comment"):
        res = invoke_pr(shop, event, fake, monkeypatch, "--post")
        assert res.exit_code == 0 and said in res.output, res.output
    assert len(fake.comments) == 3 and fake.comments[1]["body"] == f"{MARKER} what does this line do?"


@pytest.mark.parametrize(
    "answer",
    [
        (200, {"errors": [{"message": "API rate limit exceeded"}]}),
        (200, {"data": {"node": None}}),  # as for a node that the token may not see
        (200, {"data": {"node": {}}}),
        (502, {"message": "Bad Gateway"}),
    ],
)
def test_a_job_stays_green_when_github_does_not_say_who_wrote_the_comment(shop, tmp_path, monkeypatch, answer):
    event = write_event(tmp_path, shop[0])
    fake = FakeGitHub()
    invoke_pr(shop, event, fake, monkeypatch, "--post")
    before = [c["body"] for c in fake.comments]
    fake.tells_nothing = httpx.Response(answer[0], json=answer[1])
    res = invoke_pr(shop, event, fake, monkeypatch, "--post")
    assert res.exit_code == 0 and "the comment was not updated" in res.output, res.output
    assert [c["body"] for c in fake.comments] == before


def test_dry_run_prints_the_comment_and_writes_the_job_summary(shop, tmp_path, monkeypatch):
    event = write_event(tmp_path, shop[0])
    summary = tmp_path / "summary.md"
    out = tmp_path / "comment.md"
    res = invoke_pr(shop, event, None, monkeypatch, "--output", str(out), env={"GITHUB_STEP_SUMMARY": str(summary)})
    assert res.exit_code == 0, res.output
    assert MARKER in res.output and "Changed symbols" in res.output
    assert out.read_text().startswith(MARKER)
    assert "Changed symbols" in summary.read_text() and MARKER not in summary.read_text()


def test_a_fork_token_that_cannot_comment_still_passes_with_the_summary(shop, tmp_path, monkeypatch):
    event = write_event(tmp_path, shop[0], head_repo="someone/shop-fork")
    summary = tmp_path / "summary.md"
    res = invoke_pr(
        shop, event, FakeGitHub(status=403), monkeypatch, "--post", env={"GITHUB_STEP_SUMMARY": str(summary), "GITHUB_ACTIONS": "true"}
    )
    assert res.exit_code == 0, res.output
    assert "::warning::could not post the comment" in res.output
    assert "Changed symbols" in summary.read_text()


def test_fail_on_gates_the_job(shop, tmp_path, monkeypatch):
    event = write_event(tmp_path, shop[0])
    res = invoke_pr(shop, event, None, monkeypatch, "--fail-on", "new-dead")
    assert res.exit_code == 1 and "1 new dead symbols" in res.output
    assert invoke_pr(shop, event, None, monkeypatch, "--fail-on", "removed-referenced").exit_code == 0


def test_pr_json_and_local_base_head_without_an_event(shop, monkeypatch):
    root, db = shop
    res = CliRunner().invoke(
        cli, ["pr", "--base", "main", "--head", "feature", "--db", str(db), "--repo", str(root), "--json"], catch_exceptions=False
    )
    assert res.exit_code == 0, res.output
    report = json.loads(res.output[res.output.index("{") :])
    assert {c["name"] for c in report["changed"]} == {"price_of", "legacy_discount"}


@pytest.mark.parametrize("command", [("pr", "--head", "feature"), ("prepush", "--committed")], ids=["pr", "prepush"])
def test_a_failed_check_is_not_an_empty_findings_section(shop, monkeypatch, command):
    def broken_checks(*args, **kwargs):
        raise RuntimeError("checks failed in fixture")

    monkeypatch.setattr("code_intel.review.engine.review", broken_checks)
    root, db = shop
    args = [*command, "--base", "main", "--db", str(db), "--repo", str(root), "--json"]
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert "findings" not in report
    assert report["checks"]["error"] == "RuntimeError: checks failed in fixture"
    assert {item["name"] for item in report["changed"]} == {"price_of", "legacy_discount"}
    guarded = CliRunner().invoke(cli, [*args, "--fail-on", "error"], catch_exceptions=False)
    assert guarded.exit_code == 1
    assert "graph checks did not run: RuntimeError: checks failed in fixture" in guarded.stderr


def test_prepush_compares_the_branch_with_main(shop):
    root, db = shop
    res = CliRunner().invoke(cli, ["prepush", "--db", str(db), "--repo", str(root), "--json"], catch_exceptions=False)
    assert res.exit_code == 0, res.output
    report = json.loads(res.output)
    assert report["spec"].startswith("main...HEAD")
    assert {c["name"] for c in report["changed"]} == {"price_of", "legacy_discount"}
    md = CliRunner().invoke(cli, ["prepush", "--db", str(db), "--repo", str(root), "--markdown"], catch_exceptions=False)
    assert MARKER in md.output and "Suggested tests" in md.output
    gate = CliRunner().invoke(cli, ["prepush", "--db", str(db), "--repo", str(root), "--fail-on", "new-dead"])
    assert gate.exit_code == 1


def _report(tmp_path, base: dict[str, str], head: Mapping[str, str | None]) -> dict:
    """The report for one commit that turns *base* into *head* (None: the file is deleted), from a graph built at the
    head."""
    from code_intel.db import GraphStore
    from code_intel.pr.report import build_report
    from code_intel.tests.graph_fixture import build_python_graph, write_repo
    from code_intel.tests.review_fixture import git as g

    root = tmp_path / "repo"
    write_repo(root, base)
    g(root, "commit", "-q", "-m", "base")
    for gone in (path for path, text in head.items() if text is None):
        (root / gone).unlink()
    graph = build_python_graph(root, {path: text for path, text in head.items() if text is not None})
    g(root, "commit", "-q", "-am", "head")
    store = tmp_path / "graph"
    store.mkdir(parents=True)
    a = GraphStore(store / "graph.db")
    a.init_db()
    a.bulk_load(graph)
    report = build_report(a, str(root), "HEAD~1..HEAD")
    report.pop("elapsed_ms")
    return report


def test_removed_symbol_still_referenced_is_reported(tmp_path):
    """A deleted function whose name another file still reads: the head graph has no node for it, the diff does."""
    from code_intel.tests.review_fixture import BASE_FILES

    base = {
        **BASE_FILES,
        "shop/promo.py": "def apply_promo(total):\n    return total * 0.9\n",
        "shop/billing.py": "from shop.promo import apply_promo\n\n\ndef bill(t):\n    return apply_promo(t)\n",
    }
    report = _report(tmp_path, base, {**base, "shop/promo.py": "def other():\n    return 1\n"})
    (gone,) = report["removed"]
    assert gone["name"] == "apply_promo" and gone["file_path"] == "shop/promo.py"
    assert [r["file_path"] for r in gone["referenced_by"]] == ["shop/billing.py"]
    assert report["counts"]["removed_referenced"] == 1


# A hub: price_of has eight callers in the catalogue. The tests below differ only in how tests reach it.
PRICING = {
    "shop/__init__.py": "",
    "shop/pricing.py": 'def price_of(item):\n    return item["price"]\n',
    "shop/catalog.py": "from shop.pricing import price_of\n"
    + "".join(f"\n\ndef shelf_{i}(item):\n    return price_of(item)\n" for i in range(8)),
    "tests/__init__.py": "",
}
PRICE_CHANGED = {"shop/pricing.py": 'def price_of(item):\n    return round(item["price"], 2)\n'}


def test_a_caller_edited_only_in_a_comment_is_not_outside_the_diff(tmp_path):
    user = "from shop.pricing import price_of\n\n\ndef total(item):\n    return price_of(item)\n"
    base = {**PRICING, "shop/cart.py": user}
    report = _report(tmp_path, base, {**base, **PRICE_CHANGED, "shop/cart.py": user.rstrip() + "  # rounded\n"})
    assert "total" not in {r["name"] for r in report["outside_callers"]} and len(report["outside_callers"]) == 8
    assert {r["name"]: r["in_diff"] for r in report["tiers"]["uses_it"]}["total"]


def test_the_diff_of_one_commit_can_be_named_as_git_names_it(tmp_path):
    report = _report(tmp_path, PRICING, {**PRICING, **PRICE_CHANGED})
    adapter = GraphStore(tmp_path / "graph" / "graph.db")
    adapter.init_db(read_only=True)
    for spec in ("HEAD^!", "HEAD^-"):
        same = build_report(adapter, str(tmp_path / "repo"), spec)
        assert (same["changed"], same["tiers"]) == (report["changed"], report["tiers"])


def test_a_spec_that_names_no_two_sides_is_refused_with_a_message(tmp_path):
    _report(tmp_path, PRICING, {**PRICING, **PRICE_CHANGED})
    adapter = GraphStore(tmp_path / "graph" / "graph.db")
    adapter.init_db(read_only=True)
    with pytest.raises(DiffError, match="unknown git ref"):
        build_report(adapter, str(tmp_path / "repo"), "HEAD^@")


def test_a_hub_whose_only_test_is_four_calls_away_is_tested(tmp_path):
    """test_page → page → section → shelf_0 → price_of. A three-hop search called the hub untested (and
    ``--fail-on untested-hub`` failed the job); tests_for's selection reaches it. A test file the diff edits outside
    any test is listed after the selected ones."""
    base = {
        **PRICING,
        "shop/listing.py": "from shop.catalog import shelf_0\n\n\ndef section(item):\n    return shelf_0(item)\n\n\n"
        "def page(item):\n    return section(item)\n",
        "tests/test_listing.py": 'from shop.listing import page\n\n\ndef test_page():\n    assert page({"price": 2}) == 2\n',
        "tests/test_misc.py": "import sys\n\nsys.setrecursionlimit(1000)\n\n\ndef test_limit():\n    assert sys\n",
    }
    head = {**base, **PRICE_CHANGED, "tests/test_misc.py": base["tests/test_misc.py"].replace("(1000)", "(2000)")}
    report = _report(tmp_path, base, head)
    (hub,) = report["hubs"]
    assert (hub["name"], hub["untested"], hub["tests"]) == ("price_of", False, ["tests/test_listing.py"])
    assert report["counts"]["untested_hubs"] == 0
    assert report["tests"] == ["tests/test_listing.py", "tests/test_misc.py"]


def test_the_tests_to_run_are_the_tests_with_a_direct_path(tmp_path):
    """Listed: a fixture's users (not the conftest.py that holds it), and a test that calls total() on the Cart a
    fixture builds (read from its source). Not listed, but counted for the hub: a test that only holds a Cart (it
    may run total()), and a test named after the function that does not call it (a guess)."""
    base = {
        **PRICING,
        "shop/cart.py": "from shop.pricing import price_of\n\n\nclass Cart:\n    def total(self, items):\n"
        "        return sum(price_of(i) for i in items)\n\n    def size(self):\n        return 0\n",
        "tests/conftest.py": "import pytest\n\nfrom shop.cart import Cart\nfrom shop.pricing import price_of\n\n\n"
        '@pytest.fixture\ndef priced():\n    return price_of({"price": 1})\n\n\n'
        "@pytest.fixture\ndef cart():\n    return Cart()\n",
        "tests/test_checkout.py": 'def test_total(cart):\n    assert cart.total([{"price": 1}]) == 1\n',
        "tests/test_pricing.py": "def test_price_of_is_documented():\n    assert True\n",
        "tests/test_priced.py": "def test_priced(priced):\n    assert priced == 1\n",
        "tests/test_cart.py": "from shop.cart import Cart\n\n\ndef test_size():\n    assert Cart().size() == 0\n",
    }
    report = _report(tmp_path, base, {**base, **PRICE_CHANGED})
    assert sorted(report["tests"]) == ["tests/test_checkout.py", "tests/test_priced.py"]
    (hub,) = report["hubs"]
    assert not hub["untested"]
    assert set(hub["tests"]) == {"tests/test_checkout.py", "tests/test_priced.py", "tests/test_cart.py", "tests/test_pricing.py"}


# A nested def holds the change, and its owner returns it rather than calling it: no call edge reaches it, so tests
# reach it only through the def that owns it (the nested hop).
NESTED = {
    **PRICING,
    "shop/pricing.py": PRICING["shop/pricing.py"]
    + "\n\ndef make_rounder():\n    def rounded(value):\n        return value\n\n    return rounded\n",
    "shop/cart.py": "from shop.pricing import make_rounder, price_of\n\n\nclass Cart:\n    def total(self, items):\n"
    "        return make_rounder()(sum(price_of(i) for i in items))\n\n    def size(self):\n        return 0\n",
    "tests/conftest.py": "import pytest\n\nfrom shop.cart import Cart\n\n\n@pytest.fixture\ndef cart():\n    return Cart()\n",
    "tests/test_checkout.py": 'def test_total(cart):\n    assert cart.total([{"price": 1}]) == 1\n',
    "tests/test_cart.py": "from shop.cart import Cart\n\n\ndef test_size():\n    assert Cart().size() == 0\n",
}
NESTED_HEAD = {**NESTED, "shop/pricing.py": NESTED["shop/pricing.py"].replace("return value", "return round(value, 2)")}


def _memory_views(monkeypatch) -> list:
    """The in-memory views the report builds from now on."""
    import code_intel.pr.report as report

    made: list = []
    real = report.MemoryView

    def spy(graph):
        view = real(graph)
        made.append(tuple(weakref.ref(item) for item in (view, next(iter(graph.iter_nodes())), next(iter(graph.iter_edges())))))
        return view

    monkeypatch.setattr(report, "MemoryView", spy)
    return made


@pytest.mark.parametrize("command", [("pr", "--head", "feature"), ("prepush", "--committed")], ids=["pr", "prepush"])
def test_report_releases_its_graph_before_review(shop, monkeypatch, command):
    root, db = shop
    made = _memory_views(monkeypatch)
    opened, alive = [], []
    open_graph, attach = commands.open_graph, findings.attach

    def record(path):
        store = open_graph(path)
        opened.append(store)  # A removed-name lookup can still reference the closed adapter.
        return store

    def review(*args, **kwargs):
        (store,) = opened
        (objects,) = made
        alive.append((store._conn is not None, store._held is not None, *(ref() is not None for ref in objects)))
        return attach(*args, **kwargs)

    monkeypatch.setattr(commands, "open_graph", record)
    monkeypatch.setattr(findings, "attach", review)
    args = [*command, "--base", "main", "--db", str(db), "--repo", str(root), "--json"]
    enabled = gc.isenabled()
    gc.disable()
    try:
        result = CliRunner().invoke(cli, args, catch_exceptions=False)
    finally:
        if enabled:
            gc.enable()
    assert result.exit_code == 0, result.output
    assert alive == [(False, False, False, False, False)]  # database, rows, view, node and link
    assert "verdict" in json.loads(result.stdout)["checks"]


def test_the_selection_reads_the_graph_from_memory_and_picks_the_tests_the_database_picks(tmp_path, monkeypatch):
    """A lookup per read, not a query, and the same report: tests, hubs and all."""
    made = _memory_views(monkeypatch)
    from_memory = _report(tmp_path / "memory", NESTED, NESTED_HEAD)
    assert len(made) == 1
    monkeypatch.setattr("code_intel.pr.report._selection_graph", lambda adapter: adapter)
    from_db = _report(tmp_path / "db", NESTED, NESTED_HEAD)
    assert len(made) == 1
    assert from_memory == from_db
    assert from_db["changed"][0]["name"] == "rounded"
    assert "tests/test_checkout.py" in from_db["tests"]  # through the owner of the changed nested def

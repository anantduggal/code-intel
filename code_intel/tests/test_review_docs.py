"""Doc facts: the project's own docs and docstrings on a change, read at the base, ranked, capped, and shown in their
own section of the evidence block, after a code part that stays as it was."""

from __future__ import annotations

from code_intel.review.docs import doc_facts
from code_intel.review.engine import review
from code_intel.review.facts import DOC_RULE, Fact, cited_code, docs_section, evidence_block, merge

CART = '''"""Carts and their totals."""


class Cart:
    def __init__(self, items):
        self.items = items

    def total(self):
        """The sum of the items, never negative.

        Refunds are separate lines, so a cart never totals below zero."""
        return sum(self.items)

    def _cache(self):
        """Private: not a contract."""
        return None
'''
API = "from shop.cart import Cart\n\n\ndef checkout(items):\n    return Cart(items).total() + 1\n"
ADR = "# 1. Totals\n\nCart.total never goes below zero: refunds are their own lines.\nSo checkout can charge it as is.\n\nUnrelated.\n"
CHANGES = "# Changes\n\n- Cart.total counts every item once.\n"


def _shop(git_repo, **docs: str):
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.write("shop/api.py", API)
    for path, text in {"docs/decisions/0001-totals.md": ADR, "CHANGES.md": CHANGES, **docs}.items():
        repo.write(path, text)
    repo.commit("base")
    return repo


def _changed(repo, **files: str):
    repo.write("shop/cart.py", CART.replace("return sum(self.items)", "return sum(self.items) - 1"))
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("change total")
    return review(repo.path, "HEAD~1..HEAD")


def _ids(facts) -> list[str]:
    return [f.id for f in facts]


def test_a_doc_passage_naming_a_changed_method_is_a_fact_with_its_paragraph_read_at_the_base(git_repo):
    repo = _shop(git_repo)
    report = _changed(repo, **{"docs/decisions/0001-totals.md": ADR.replace("never goes below zero", "may go negative")})
    fact = {f.id: f for f in doc_facts(repo.path, report)}["doc:docs/decisions/0001-totals.md:3"]
    assert (fact.kind, fact.symbol, fact.line) == ("doc", "Cart.total", 3)
    assert [n for n, _ in fact.passage] == [3, 4]  # its paragraph: up to the blank line, not "Unrelated."
    assert "never goes below zero" in fact.text  # the base: a change cannot justify itself with its own doc edit


def test_a_doc_line_ends_where_git_ends_it(git_repo):
    """What follows a form feed is text of the same line, and the lines below it keep their numbers."""
    repo = _shop(git_repo, **{"README.md": "# Shop \f by hand\n\nCart.total is explained here.\n"})
    text = {f.id: f.text for f in doc_facts(repo.path, _changed(repo))}
    assert text["doc:README.md:3"] == "Cart.total is explained here."


def test_a_short_bare_name_is_not_searched_in_prose(git_repo):
    repo = _shop(git_repo, **{"README.md": "# Shop\n\nThe total of a cart is shown at checkout.\n"})
    assert not any(f.path == "README.md" for f in doc_facts(repo.path, _changed(repo)))


def test_the_base_docstrings_of_the_changed_public_symbols_and_their_module_are_facts(git_repo):
    repo = _shop(git_repo)
    facts = {f.id: f for f in doc_facts(repo.path, _changed(repo))}
    method = facts["doc:shop/cart.py:9"]
    assert (method.text, method.fact) == ("The sum of the items, never negative.", "the docstring of `total`, at the base")
    assert [n for n, _ in method.passage] == [9, 10, 11]
    assert "doc:shop/cart.py:1" in facts  # the module's
    assert not any("Private" in t for f in facts.values() for _, t in f.passage)


def test_a_docs_root_outside_the_repository_is_searched_and_named_by_its_folder(git_repo, tmp_path):
    repo = _shop(git_repo)
    root = tmp_path / "handbook"
    (root / "guides").mkdir(parents=True)
    (root / "guides" / "money.md").write_text("# Money\n\nCharge Cart.total as it is.\n")
    (root / ".drafts").mkdir()
    (root / ".drafts" / "old.md").write_text("Cart.total used to round.\n")
    ids = _ids(doc_facts(repo.path, _changed(repo), roots=[root]))
    assert "doc:handbook/guides/money.md:3" in ids
    assert not any(".drafts" in i for i in ids)


def test_a_docs_root_in_a_repository_is_read_as_git_sees_it(git_repo, tmp_path):
    repo = _shop(git_repo)
    other = git_repo("handbook")
    text = "# Money\n\nCharge Cart.total as it is.\n"
    for path in ("money.md", "mine.md"):
        other.write(path, text)
    other.write(".gitignore", "ignored.md\n")
    other.commit("handbook")
    other.git("update-index", "--skip-worktree", "mine.md")
    other.write("mine.md", text + "\nCart.total has the password of mine.\n")
    other.write("ignored.md", text)
    other.write("new.md", text)
    outside = tmp_path / "notes"
    outside.mkdir()
    (outside / "link.md").symlink_to(other.path / "mine.md")
    (outside / "chain.md").symlink_to("link.md")
    (tmp_path / "alias").symlink_to(other.path)
    report = _changed(repo)
    listed = {"handbook": ["mine", "money", "new"], "alias": ["mine", "money", "new"], "notes": ["chain", "link"]}
    for name, docs in listed.items():
        facts = [f for f in doc_facts(repo.path, report, roots=[tmp_path / name]) if f.path.startswith(name)]
        assert _ids(facts) == [f"doc:{name}/{doc}.md:3" for doc in docs] and "password" not in str(facts)


def test_passages_naming_more_changed_names_rank_first_then_design_records_before_changelogs(git_repo):
    refunds = "def apply_refunds(items):\n    return items\n"
    repo = _shop(git_repo, **{"docs/guide.md": "# Guide\n\nCart.total and apply_refunds agree on the sign.\n", "shop/refunds.py": refunds})
    report = _changed(repo, **{"shop/refunds.py": refunds.replace("return items", "return list(items)")})
    ids = _ids(doc_facts(repo.path, report))
    assert ids.index("doc:docs/guide.md:3") < ids.index("doc:docs/decisions/0001-totals.md:3")  # names two
    assert ids.index("doc:docs/decisions/0001-totals.md:3") < ids.index("doc:CHANGES.md:3")


def test_docs_are_their_own_block_section_after_a_code_part_that_is_unchanged(git_repo):
    repo = _shop(git_repo)
    report = _changed(repo)
    without = evidence_block(report)
    report.facts = merge(report.facts, doc_facts(repo.path, report))
    block = evidence_block(report)
    assert block.startswith(without + "\n\nPROJECT DOCS ON THE CHANGED CODE (")
    assert "[doc:docs/decisions/0001-totals.md:3] the project's docs on Cart.total: Cart.total never goes" in block
    assert "    >     3 | Cart.total never goes below zero: refunds are their own lines." in block
    assert block.endswith(DOC_RULE)


def test_the_docs_section_caps_its_passages_and_its_characters(git_repo):
    repo = _shop(git_repo)
    report = _changed(repo)
    assert docs_section(report) == []  # no doc facts: no section
    report.facts = merge(report.facts, doc_facts(repo.path, report))
    assert sum(x.startswith("[doc:") for x in docs_section(report, entries=1)) == 1
    assert docs_section(report, budget=0) == []


def test_a_verifier_gets_the_passage_behind_a_cited_doc_id(git_repo):
    repo = _shop(git_repo)
    report = _changed(repo)
    report.facts = merge(report.facts, doc_facts(repo.path, report))
    text = cited_code(report, ["doc:docs/decisions/0001-totals.md:3"])
    assert "      4 | So checkout can charge it as is." in text


def test_a_renamed_function_is_searched_by_its_base_name_the_name_the_docs_use(git_repo):
    repo = _shop(git_repo)
    report = _changed(repo, **{"shop/api.py": API.replace("def checkout(", "def checkout_now(")})
    fact = {f.id: f for f in doc_facts(repo.path, report)}["doc:docs/decisions/0001-totals.md:3"]
    assert fact.fact == "the project's docs on Cart.total, checkout"


def test_in_json_only_a_doc_fact_carries_its_passage(git_repo):
    repo = _shop(git_repo)
    report = _changed(repo)
    doc = doc_facts(repo.path, report)[0].to_dict()
    caller = Fact("caller:shop/api.py:5", "caller", "Cart.total", "shop/api.py", 5, "return Cart(items).total() + 1", "caller, 1 hop")
    assert doc["passage"] and "passage" not in caller.to_dict()

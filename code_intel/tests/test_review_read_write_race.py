"""A changed function reads row state, decides on it, then writes the row without re-checking it (check-then-write)."""

from __future__ import annotations

from code_intel.review.engine import review

RULE = "read-then-unconditional-write"


def _race(git_repo, code: str, *, before: str = "def other():\n    return 1\n"):
    """Review a change that turns the module *before* into *code*; the rule's findings as (line, evidence kinds)."""
    repo = git_repo("shop")
    for text in [before, code]:
        repo.write("shop/orders.py", text)
        repo.commit("change orders")
    report = review(repo.path, "HEAD~1..HEAD")
    return [(f.line, [(e.fact, e.line) for e in f.evidence]) for f in report.findings if f.rule == RULE]


GUARDED_SAVE = """def refresh(order):
    if not order.stale:
        return order
    order.stale = False
    order.total = sum(line.price for line in order.lines)
    order.save(update_fields=["stale", "total"])
    return order
"""

GUARDED_UPDATE = """class InvoiceView:
    def update(self, request):
        invoice = self.get_object()
        tag = self.etag_of(invoice)
        if tag != request.headers.get("If-Match"):
            return 412
        serializer = self.get_serializer(invoice, data=request.data)
        self.perform_update(serializer)
        return 200
"""

SQL = """def pay(conn, invoice_id):
    row = conn.execute("SELECT status, amount FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if row[0] != "open":
        return False
    conn.execute("UPDATE invoices SET status = 'paid' WHERE id = ?", (invoice_id,))
    return True
"""

BULK = """def close(ticket_id):
    ticket = Ticket.objects.get(id=ticket_id)
    if ticket.state == "open":
        Ticket.objects.filter(id=ticket_id).update(state="closed")
"""


def test_guard_then_save_points_at_the_save_and_names_the_guard_and_the_field_set(git_repo):
    [(line, evidence)] = _race(git_repo, GUARDED_SAVE)
    assert line == 6
    assert evidence == [("write", 6), ("decision", 2), ("set", 4)]


def test_guard_then_save_through_an_object_built_from_the_row(git_repo):
    [(line, evidence)] = _race(git_repo, GUARDED_UPDATE)
    assert line == 8
    assert evidence == [("write", 8), ("read", 3), ("read", 4), ("decision", 5)]


def test_sql_update_whose_where_omits_the_column_read_and_decided_on(git_repo):
    [(line, evidence)] = _race(git_repo, SQL)
    assert line == 5
    assert evidence == [("write", 5), ("read", 2), ("decision", 3)]


def test_bulk_update_whose_filter_omits_the_column_decided_on(git_repo):
    [(line, evidence)] = _race(git_repo, BULK)
    assert line == 4
    assert evidence == [("write", 4), ("read", 2), ("decision", 3)]


SAFE = [
    (SQL.replace('WHERE id = ?"', "WHERE id = ? AND status = 'open'\""), "the WHERE re-checks the column"),
    (
        SQL.replace('    conn.execute("UPDATE', '    done = conn.execute("UPDATE').replace(
            "    return True", "    return done.rowcount == 1"
        ),
        "the row count is read",
    ),
    (
        SQL.replace('WHERE id = ?", (invoice_id,)).fetchone()', 'WHERE id = ? FOR UPDATE", (invoice_id,)).fetchone()'),
        "the read locks the row",
    ),
    (BULK.replace("Ticket.objects.get(", "Ticket.objects.select_for_update().get("), "the read locks the row"),
    (BULK.replace("filter(id=ticket_id)", 'filter(id=ticket_id, state="open")'), "the filter re-checks the state"),
    (
        SQL.replace('WHERE id = ?", (invoice_id,))\n', 'WHERE id = ? AND version = ?", (invoice_id, 3))\n'),
        "a version column guards the write",
    ),
    (
        GUARDED_SAVE.replace("    order.stale = False\n    order.total = sum(line.price for line in order.lines)\n", ""),
        "no field of the row is set after the guard",
    ),
    (
        "def merge(cfg, extra):\n    if cfg.get('frozen'):\n        return cfg\n    cfg.update(extra)\n    return cfg\n",
        "a dict update is not a row write",
    ),
    ("def refresh(order):\n    order.stale = False\n    order.save()\n", "nothing is decided before the write"),
]


def test_safe_or_unrelated_writes_are_not_flagged(git_repo):
    """One review of all of them, each in its own module, beside a race that is told."""
    repo = git_repo("shop")
    modules = {f"shop/case_{n}.py": why for n, (_, why) in enumerate(SAFE)} | {"shop/race.py": "a race"}
    for path in modules:
        repo.write(path, "def other():\n    return 1\n")
    repo.commit("before")
    for path, code in zip(modules, [*(code for code, _ in SAFE), SQL], strict=True):
        repo.write(path, code)
    repo.commit("change orders")
    report = review(repo.path, "HEAD~1..HEAD")
    assert [modules[f.path] for f in report.findings if f.rule == RULE] == ["a race"]


def test_a_race_in_a_function_the_change_does_not_touch_is_not_reported(git_repo):
    assert not _race(git_repo, SQL + "\n\ndef other():\n    return 2\n", before=SQL + "\n\ndef other():\n    return 1\n")


def test_the_race_reaches_the_review_json_and_the_review_context_with_the_read_and_guard_as_proof(git_repo):
    from code_intel.review import review_context

    repo = git_repo("shop")
    for text in ["def other():\n    return 1\n", GUARDED_UPDATE]:
        repo.write("shop/orders.py", text)
        repo.commit("change orders")
    report = review(repo.path, "HEAD~1..HEAD")
    assert [f["line"] for f in report.to_dict()["findings"] if f["rule"] == RULE] == [8]
    [flag] = [f for f in review_context.build(report)["flags"] if f["rule"] == RULE]
    assert [(p["line"], p["snippet"]) for p in flag["proof"]] == [
        (8, "self.perform_update(serializer)"),
        (3, "invoice = self.get_object()"),
        (4, "tag = self.etag_of(invoice)"),
        (5, 'if tag != request.headers.get("If-Match"):'),
    ]

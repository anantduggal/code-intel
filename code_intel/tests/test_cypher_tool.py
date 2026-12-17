"""The cypher tool's rules, one per test: how the validator reads a query, how LIMIT is added, and what the reply holds.

test_security_s1.py replays the exploits against a real database; these tests pin the reading rules the validator
depends on, with no database (format_cypher gets a stand-in adapter).
"""

from __future__ import annotations

import pytest

from code_intel.mcp.tools.cypher import _inject_limit, format_cypher, validate_read_query

UNTERMINATED = "unterminated string, name or comment"


# -- how the validator reads a query -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "RETURN 'it''s SET' AS x",  # a doubled quote stays inside the literal
        "RETURN \"SET 'x' LOAD\" AS x",  # the other quote kind is just a character
        "RETURN `a\\` AS x",  # no backslash escapes in a backtick name: the name ends at the second backtick
        "RETURN `SET` AS x",
        "RETURN 1 // SET",  # a line comment runs to the end
        "RETURN 1 // SET\n",
        "RETURN 1 /* SET\n LOAD */",
        "RETURN 1 /*/ SET */",  # a block comment's end is looked for after its opening
        "/* comment */ MATCH (n) RETURN n",  # the first word is the first word of code
        "// comment\nRETURN 1",
        "match (n) return n",  # clause words in any case
    ],
)
def test_literals_names_and_comments_hide_their_words(query):
    assert validate_read_query(query) is None


@pytest.mark.parametrize(
    "query",
    [
        "RETURN '\\' SET x // '",  # only the reading WITHOUT backslash escapes puts SET in code
        "RETURN '\\' AS a, ' SET x // '",  # only the reading WITH backslash escapes puts SET in code
    ],
)
def test_a_query_must_pass_both_readings_of_backslashes(query):
    assert validate_read_query(query) == "contains `SET`: only reading clauses are allowed"


@pytest.mark.parametrize(
    "query",
    ["RETURN 'abc", 'RETURN "abc', "RETURN `abc", "RETURN 'abc\\'", "RETURN 1 /* SET", "RETURN 1 /*/", "RETURN 'a' '"],
)
def test_an_unclosed_literal_name_or_comment_is_rejected(query):
    assert validate_read_query(query) == UNTERMINATED


@pytest.mark.parametrize("query", ["MATCH (n) RETURN n.set, n.load", "MATCH (n:Copy) RETURN n", "RETURN $set"])
def test_a_clause_word_after_a_dot_colon_or_dollar_is_a_name(query):
    assert validate_read_query(query) is None


def test_a_clause_word_after_anything_else_is_rejected():
    assert validate_read_query("MATCH (n) RETURN n,set") == "contains `SET`: only reading clauses are allowed"
    assert validate_read_query("MATCH (n)SET n.a = 1") == "contains `SET`: only reading clauses are allowed"


#: Every clause word outside the reading set, written out here rather than read from the module, so that a word
#: dropped from the validator fails a test.
_NOT_READING = (
    "LOAD COPY CALL ATTACH DETACH INSTALL UNINSTALL EXTENSION EXPORT IMPORT USE CREATE MERGE SET DELETE REMOVE DROP"
    " ALTER TRUNCATE FOREACH BEGIN COMMIT ROLLBACK CHECKPOINT TRANSACTION PROJECT YIELD FROM EXPLAIN PROFILE"
).split()


@pytest.mark.parametrize("word", _NOT_READING)
def test_every_clause_outside_the_reading_set_is_rejected_anywhere(word):
    assert validate_read_query(f"MATCH (n) {word.lower()} x") == f"contains `{word}`: only reading clauses are allowed"


@pytest.mark.parametrize(
    ("query", "first"),
    [
        ("", "(nothing)"),
        ("  ;", "(nothing)"),
        ("'MATCH'", "(nothing)"),
        ("SET x", "SET"),
        ("profile MATCH (n)", "PROFILE"),
    ],
)
def test_a_query_must_start_with_a_reading_clause(query, first):
    reason = validate_read_query(query)
    assert reason is not None
    assert reason.startswith(f"starts with `{first}`")


@pytest.mark.parametrize("query", ["RETURN 1;", "RETURN 1 ;  ", "RETURN 1;;", "RETURN ';' AS x", "RETURN 1 // ;"])
def test_trailing_semicolons_and_semicolons_in_literals_are_one_statement(query):
    assert validate_read_query(query) is None


@pytest.mark.parametrize("query", ["RETURN 1; RETURN 2", "RETURN 1; ;", "RETURN 1;\n;"])
def test_a_semicolon_between_statements_is_rejected(query):
    assert validate_read_query(query) == "more than one statement"


# -- LIMIT -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "sent"),
    [
        ("MATCH (n) RETURN n", "MATCH (n) RETURN n LIMIT 100"),
        ("MATCH (n) RETURN n;\n", "MATCH (n) RETURN n LIMIT 100"),
        ("MATCH (n) RETURN n LIMIT 7", "MATCH (n) RETURN n LIMIT 7"),
        ("MATCH (n) RETURN n limit 1000", "MATCH (n) RETURN n limit 1000"),
        ("MATCH (n) RETURN n LIMIT 1001;", "MATCH (n) RETURN n LIMIT 1000;"),
        ("MATCH (n) RETURN n Limit  50000 ", "MATCH (n) RETURN n Limit  1000 "),
    ],
)
def test_limit_defaults_to_100_and_is_capped_at_1000(query, sent):
    assert _inject_limit(query) == sent


# -- the reply ---------------------------------------------------------------------------------------------------


class _Adapter:
    """Stands in for KuzuAdapter: records each query and answers with fixed rows, or raises."""

    def __init__(self, answer):
        self.answer = answer
        self.queries: list[str] = []

    def query_read_only(self, query):
        self.queries.append(query)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_a_rejected_query_is_never_run():
    adapter = _Adapter([[1]])
    out = format_cypher(adapter, "MATCH (n) SET n.a = 1", "STALE\n")  # type: ignore[arg-type]
    assert adapter.queries == []
    assert out.startswith("STALE\n\n# Cypher Query\n\n**Query rejected:** contains `SET`")
    assert "```cypher" not in out and "Next Steps" not in out


def test_the_reply_shows_the_query_as_run_and_its_rows_as_a_numbered_table():
    adapter = _Adapter([["a", 1], ["b", None], ["c", 2.5]])
    out = format_cypher(adapter, "MATCH (n) RETURN n.name, n.line", "")  # type: ignore[arg-type]
    assert adapter.queries == ["MATCH (n) RETURN n.name, n.line LIMIT 100"]
    assert out.startswith("# Cypher Query\n\n```cypher\nMATCH (n) RETURN n.name, n.line LIMIT 100\n```\n")
    table = "| col_0 | col_1 |\n| ----- | ----- |\n| a     | 1     |\n| b     | None  |\n| c     | 2.5   |"
    assert f"```\n\n{table}\n\n\n## Next Steps\n" in out  # a blank line between the table and the hints
    assert "Refine your query" in out  # the hints for a query that found rows


def test_no_rows_says_so_and_hints_at_the_syntax():
    out = format_cypher(_Adapter([]), "MATCH (n) RETURN n", "")  # type: ignore[arg-type]
    assert "No results.\n" in out
    assert "Check your query syntax" in out


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("Binder exception: no n.nme"),  # what Kuzu raises
        TypeError("Multiple statements not supported."),  # what KuzuAdapter.query_read_only raises itself
    ],
)
def test_a_failing_query_returns_its_error_with_suggestions(error):
    out = format_cypher(_Adapter(error), "MATCH (n) RETURN n.nme", "")  # type: ignore[arg-type]
    assert f"**Query error:** {error}\n" in out
    assert "**Suggestions:**" in out and "repo://schema" in out
    assert out.index("**Query error:**") < out.index("**Suggestions:**") < out.index("## Next Steps")
    assert "Check your query syntax" in out  # the hints for a query that found nothing


@pytest.mark.parametrize("answer", [[["a"]], [], RuntimeError("boom")])
def test_hints_can_be_left_out(answer):
    out = format_cypher(_Adapter(answer), "MATCH (n) RETURN n", "", include_hints=False)  # type: ignore[arg-type]
    assert "Next Steps" not in out
    assert out.startswith("# Cypher Query\n")

"""Which tool answers which question, in the words of the version that is installed.

The server gives these rules in its instructions, and ``code-intel rules`` prints them. They are written into no file of a project: what
stands there stays as it was on the day of ``code-intel setup``, and an agent would go on by it after each upgrade.
"""

from __future__ import annotations

from collections.abc import Iterable

#: A project can hold a block and skills of an earlier version, which say something else. Said in the server's instructions and, since a
#: subagent of Claude Code does not get these, in the description of one tool that each agent sees.
HOLDS = "What this server says holds over older code-intel rules and skills in the project."

# One rule per question type: (candidate tool names, best first; the rule, with {tool} for the chosen name, or one by tool).
# A rule is written only when one of its tools is served, so the block never names a tool the agent cannot call.
# One question, one call: with a rule for `callers`, one for `impact` and one for `context` that all fit "who uses X", an agent asked
# all three and then searched the text, five turns where a search alone took two (32 runs with Codex, 16 changes, lab).
RULES: tuple[tuple[tuple[str, ...], str | dict[str, str]], ...] = (
    (
        ("explain",),
        "**How does X work, what is X, explain X** (a feature, a subsystem, in any words): MUST call `{tool}` first, with the "
        "user's words for the topic, before listing, grepping or reading files. One answer has the functions it runs through, "
        "in order, with their code. Read a file only for lines that the answer says it left out.",
    ),
    (
        ("callers", "context"),
        {
            "callers": "**Who calls X, where is X used, what has to change with X**: MUST call `{tool}` on X (`path:X` where you know its file), once, before you "
            "grep or edit. Its answer holds every direct user that the graph has, with its line of code, and every other line in the files that names X: "
            "no Grep for X after it, and no second tool.",
            "context": "**Who calls X, where is X used**: MUST call `{tool}` on X before grepping. Grep misses calls through `self`, "
            "`super()` and inherited or overridden methods, and it matches same-name methods of other classes.",
        },
    ),
    (
        ("impact",),
        "**What a change of X reaches beyond its direct users (the callers of its callers), and which tests to run**: call "
        "`{tool}` on X, once. It has followed every name that it lists, to the depth you asked for: no call and no Grep for those names, but the commands that it gives itself. "
        '"Whole" means that no user is missing. Without it, or after "Whole, but", read the lines that it names, and only those; where one '
        "is a use and the function around it is not in the list, call `{tool}` on that function, too.",
    ),
    (("context",), "**What a symbol does and what it touches**: call `{tool}` on it for its signature, callees and types."),
    (
        ("search", "query"),
        "**Where is behaviour Y implemented, when you do not know the name**: call `{tool}` with a short description "
        "and read the top hits.",
    ),
    (
        ("dead_code",),
        "**Is X dead or unused**: call `{tool}`, then confirm each candidate with Grep for dynamic use (getattr, strings, "
        "entry points, plugin registration).",
    ),
    (
        ("detect_changes", "diff_impact"),
        "**Before committing**: call `{tool}` to see which symbols the diff touches and what depends on them.",
    ),
    (
        ("impact",),
        "**Reviewing a change (a PR, a branch, a diff)**: never judge code outside the diff from memory. Start from "
        "code-intel's answer for the change: run `code-intel review-context <base>...HEAD --format markdown`, which "
        "lists the flags it raises, ranked, with their proof and code, and read it before judging. Then call `{tool}` "
        "on each changed symbol, depth 1-2, and read the lines it returns. Then, for each way the change could break "
        "(an invariant another reader relies on, moved logic that no longer behaves the same, ordering and retries, "
        "partial failure, caches, existing data, a past fix undone), run the query that could disprove it. Cite a "
        "path:line the graph returned for each claim about code outside the diff: a claim without one is UNVERIFIED.",
    ),
    (
        ("sql", "cypher"),
        "**Any other structural question** (all subclasses of X, who imports module M): use `{tool}` with a read-only "
        "query over the graph.",
    ),
)


def rules(tools: Iterable[str]) -> str:
    """The rules for the tools that are served, one to a line."""
    on = set(tools)
    lines = []
    for candidates, text in RULES:
        if (tool := next((name for name in candidates if name in on), None)) is not None:
            lines.append("- " + (text if isinstance(text, str) else text[tool]).format(tool=tool))
    lines += [
        "- Answers have file paths and line numbers: open a file only for what the answer does not show.",
        "- If a result names something that it lacks (a file that is not in the graph yet, callers farther than the depth you asked for), "
        "look up that alone.",
        "- For literal text (an error message, a string constant, a config key, a file name), plain Grep is right: the graph adds nothing there.",
        "- The server compares the graph with the files at each question, also with edits that are not committed: never rebuild it, unless an "
        "answer ends with a line that a changed file is not in it yet.",
    ]
    return "\n".join(lines) + "\n"

"""In-symbol facts: what a change did inside the code it changed, model-free, in three settings: a MODIFIED function
(base vs head of its own body), an ADDED function (head-only kinds: nothing to compare against), and the MODULE-LEVEL
statements of a file as one unit (symbol "<module>").

Each PLANT is one bug of one kind, planted in a function's body; the pass must state that kind at the planted head line
(within LINE_SLACK; the review's judge window is +-10). Each CLEAN TWIN is the same kind of edit done safely; the pass
must not state that kind for it. Each NOISE case is an edit that changes nothing a reader must check; it gets no fact.
The fixtures check themselves first (their marker line exists once, the symbol's body really differs), so a spec that
fails points at the pass, not at its fixture.
"""

from __future__ import annotations

import ast
import textwrap
from dataclasses import dataclass

import pytest

PATH = "shop/orders.py"
LINE_SLACK = 2


def body_facts(path: str, base: str | None, head: str | None):
    from code_intel.review.body_facts import body_facts as run

    return run(path, base, head)


def src(text: str) -> str:
    return textwrap.dedent(text).lstrip("\n")


def line_of(text: str, marker: str) -> int:
    """The 1-based line holding *marker*; the marker must be on exactly one line."""
    hits = [n for n, line in enumerate(text.splitlines(), 1) if marker in line]
    assert len(hits) == 1, f"fixture: {marker!r} is on lines {hits}"
    return hits[0]


@dataclass(frozen=True)
class Case:
    name: str
    kind: str
    base: str
    head: str
    symbol: str
    at: str = ""  # a text on the head line the fact must point at (PLANTS only)
    mentions: tuple[str, ...] = ()  # texts the fact's `what` must quote
    setting: str = "modified"  # modified | added | module


MODIFIED_PLANTS = [
    Case(
        "none check removed",
        "guard_removed",
        src("""
            def total(cart):
                if cart is None:
                    return 0
                return sum(item.price for item in cart.items)
        """),
        src("""
            def total(cart):
                return sum(item.price for item in cart.items)
        """),
        "total",
        at="return sum(item.price",
        mentions=("cart is None",),
    ),
    Case(
        "raise guard removed",
        "guard_removed",
        src("""
            def withdraw(account, amount):
                if amount > account.balance:
                    raise ValueError("insufficient funds")
                account.balance -= amount
                return account.balance
        """),
        src("""
            def withdraw(account, amount):
                account.balance -= amount
                return account.balance
        """),
        "withdraw",
        at="account.balance -= amount",
        mentions=("amount > account.balance",),
    ),
    Case(
        "try guard removed",
        "guard_removed",
        src("""
            DEFAULT_PORT = 8080


            def parse_port(text):
                try:
                    return int(text)
                except ValueError:
                    return DEFAULT_PORT
        """),
        src("""
            DEFAULT_PORT = 8080


            def parse_port(text):
                return int(text)
        """),
        "parse_port",
        at="return int(text)",
    ),
    Case(
        "comparison loosened",
        "condition_changed",
        src("""
            MAX_RETRIES = 3


            def should_retry(retries, error):
                if retries < MAX_RETRIES:
                    return error.transient
                return False
        """),
        src("""
            MAX_RETRIES = 3


            def should_retry(retries, error):
                if retries <= MAX_RETRIES:
                    return error.transient
                return False
        """),
        "should_retry",
        at="if retries <= MAX_RETRIES",
        mentions=("<=",),
    ),
    Case(
        "and became or",
        "condition_changed",
        src("""
            def allowed(user, doc):
                if user.active and doc.owner == user.id:
                    return True
                return False
        """),
        src("""
            def allowed(user, doc):
                if user.active or doc.owner == user.id:
                    return True
                return False
        """),
        "allowed",
        at="if user.active or doc.owner",
        mentions=("and", "or"),
    ),
    Case(
        "argument swapped for an imported constant",
        "condition_changed",
        src("""
            from config import TIMEOUT


            def expired(elapsed, timeout=TIMEOUT):
                if elapsed > timeout:
                    return True
                return False
        """),
        src("""
            from config import TIMEOUT


            def expired(elapsed, timeout=TIMEOUT):
                if elapsed > TIMEOUT:
                    return True
                return False
        """),
        "expired",
        at="if elapsed > TIMEOUT",
        mentions=("timeout", "TIMEOUT"),
    ),
    Case(
        "default changed",
        "default_changed",
        src("""
            def fetch(url, timeout=30, retries=3):
                return http_get(url, timeout=timeout, retries=retries)
        """),
        src("""
            def fetch(url, timeout=None, retries=3):
                return http_get(url, timeout=timeout, retries=retries)
        """),
        "fetch",
        at="def fetch(",
        mentions=("timeout", "30", "None"),
    ),
    Case(
        "except widened to Exception",
        "except_widened",
        src("""
            import json


            def load(text):
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return {}
        """),
        src("""
            import json


            def load(text):
                try:
                    return json.loads(text)
                except Exception:
                    return {}
        """),
        "load",
        at="except Exception:",
        mentions=("JSONDecodeError", "Exception"),
    ),
    Case(
        "except widened to bare",
        "except_widened",
        src("""
            def read_config(path):
                try:
                    return parse(open(path).read())
                except OSError:
                    return None
        """),
        src("""
            def read_config(path):
                try:
                    return parse(open(path).read())
                except:
                    return None
        """),
        "read_config",
        at="except:",
        mentions=("OSError",),
    ),
    Case(
        "re-raise dropped",
        "except_swallowed",
        src("""
            def save(record, store, log):
                try:
                    store.put(record)
                except StoreError:
                    log.error("save failed")
                    raise
        """),
        src("""
            def save(record, store, log):
                try:
                    store.put(record)
                except StoreError:
                    log.error("save failed")
        """),
        "save",
        at="except StoreError:",
    ),
    Case(
        "tuple arity changed",
        "return_changed",
        src("""
            def split_name(full):
                first, _, last = full.partition(" ")
                return first, last
        """),
        src("""
            def split_name(full):
                first, _, last = full.partition(" ")
                return first
        """),
        "split_name",
        at="return first",
    ),
    Case(
        "a path now falls off the end",
        "return_changed",
        src("""
            def price(item):
                if item.discount:
                    return item.base * (1 - item.discount)
                return item.base
        """),
        src("""
            def price(item):
                if item.discount:
                    return item.base * (1 - item.discount)
        """),
        "price",
        at="return item.base * (1 - item.discount)",
    ),
    Case(
        "read before set",
        "read_before_set",
        src("""
            def label(order):
                status = "new"
                if order.paid:
                    status = "paid"
                return status.upper()
        """),
        src("""
            def label(order):
                if order.paid:
                    status = "paid"
                return status.upper()
        """),
        "label",
        at="return status.upper()",
        mentions=("status",),
    ),
    Case(
        "range bound widened",
        "loop_bounds_changed",
        src("""
            def pairs(items):
                out = []
                for i in range(len(items) - 1):
                    out.append((items[i], items[i + 1]))
                return out
        """),
        src("""
            def pairs(items):
                out = []
                for i in range(len(items)):
                    out.append((items[i], items[i + 1]))
                return out
        """),
        "pairs",
        at="for i in range(len(items)):",
    ),
    Case(
        "first row skipped",
        "loop_bounds_changed",
        src("""
            def total_rows(rows):
                total = 0
                for row in rows:
                    total += row.amount
                return total
        """),
        src("""
            def total_rows(rows):
                total = 0
                for row in rows[1:]:
                    total += row.amount
                return total
        """),
        "total_rows",
        at="for row in rows[1:]:",
    ),
    Case(
        "argument sorted in place",
        "state_mutated",
        src("""
            def top(scores, n):
                return sorted(scores, reverse=True)[:n]
        """),
        src("""
            def top(scores, n):
                scores.sort(reverse=True)
                return scores[:n]
        """),
        "top",
        at="scores.sort(reverse=True)",
        mentions=("scores",),
    ),
    Case(
        "argument updated in place",
        "state_mutated",
        src("""
            def merged(defaults, overrides):
                out = dict(defaults)
                out.update(overrides)
                return out
        """),
        src("""
            def merged(defaults, overrides):
                defaults.update(overrides)
                return defaults
        """),
        "merged",
        at="defaults.update(overrides)",
        mentions=("defaults",),
    ),
    Case(
        "key renamed in the writer only",
        "name_renamed_one_side",
        src("""
            def to_row(user):
                return {"user_id": user.id, "name": user.name}


            def from_row(row):
                return User(id=row["user_id"], name=row["name"])
        """),
        src("""
            def to_row(user):
                return {"userId": user.id, "name": user.name}


            def from_row(row):
                return User(id=row["user_id"], name=row["name"])
        """),
        "to_row",
        at='"userId"',
        mentions=("user_id", "userId"),
    ),
    Case(
        "attribute renamed in the setter only",
        "name_renamed_one_side",
        src("""
            class Job:
                def start(self):
                    self.started_at = now()

                def elapsed(self):
                    return now() - self.started_at
        """),
        src("""
            class Job:
                def start(self):
                    self.start_time = now()

                def elapsed(self):
                    return now() - self.started_at
        """),
        "Job.start",
        at="self.start_time = now()",
        mentions=("started_at", "start_time"),
    ),
]

EXISTING = src("""
    def existing():
        return 1
""")

ADDED_PLANTS = [
    Case(
        "optional result used unchecked",
        "unguarded_optional",
        EXISTING,
        EXISTING
        + src("""


            def user_email(users, uid):
                user = users.get(uid)
                return user.email
        """),
        "user_email",
        at="return user.email",
        mentions=("user",),
        setting="added",
    ),
    Case(
        "new handler swallows everything",
        "except_swallowed",
        EXISTING,
        EXISTING
        + src("""


            def notify(client, msg):
                try:
                    client.send(msg)
                except Exception:
                    pass
        """),
        "notify",
        at="except Exception:",
        setting="added",
    ),
    Case(
        "new function reads a name no branch set",
        "read_before_set",
        EXISTING,
        EXISTING
        + src("""


            def grade(score):
                if score >= 90:
                    letter = "A"
                elif score >= 80:
                    letter = "B"
                return letter
        """),
        "grade",
        at="return letter",
        mentions=("letter",),
        setting="added",
    ),
    Case(
        "new function appends to its argument",
        "state_mutated",
        EXISTING,
        EXISTING
        + src("""


            def with_total(rows):
                rows.append({"name": "total", "amount": sum(r["amount"] for r in rows)})
                return rows
        """),
        "with_total",
        at="rows.append(",
        mentions=("rows",),
        setting="added",
    ),
]

ADDED_PLANTS.append(
    Case(
        "optional type argument used unchecked, past its annotation",
        "unguarded_optional",
        EXISTING,
        EXISTING
        + src("""


            import typing as t

            V = t.TypeVar("V")


            def convert(value: str, type: type[V] | None = None) -> V:
                text = value.strip()
                if not text:
                    raise ValueError("empty")
                return type.mro()[0](text)
        """),
        "convert",
        at="return type.mro()[0](text)",
        mentions=("type",),
        setting="added",
    )
)

MODULE_PLANTS = [
    Case(
        "constant value changed",
        "constant_changed",
        src("""
            TIMEOUT_S = 30


            def wait(client):
                return client.poll(TIMEOUT_S)
        """),
        src("""
            TIMEOUT_S = 3


            def wait(client):
                return client.poll(TIMEOUT_S)
        """),
        "<module>",
        at="TIMEOUT_S = 3",
        mentions=("30", "3"),
        setting="module",
    ),
    Case(
        "config key renamed where it is defined only",
        "name_renamed_one_side",
        src("""
            CONFIG = {"max_items": 10}


            def limit():
                return CONFIG["max_items"]
        """),
        src("""
            CONFIG = {"maxItems": 10}


            def limit():
                return CONFIG["max_items"]
        """),
        "<module>",
        at='CONFIG = {"maxItems"',
        mentions=("max_items", "maxItems"),
        setting="module",
    ),
    Case(
        "export dropped",
        "export_changed",
        src("""
            __all__ = ["load", "save"]


            def load(path):
                return open(path).read()


            def save(path, text):
                open(path, "w").write(text)
        """),
        src("""
            __all__ = ["load"]


            def load(path):
                return open(path).read()


            def save(path, text):
                open(path, "w").write(text)
        """),
        "<module>",
        at="__all__ = [",
        mentions=("save",),
        setting="module",
    ),
    Case(
        "module-level import fallback widened",
        "except_widened",
        src("""
            try:
                import ujson as json
            except ImportError:
                import json
        """),
        src("""
            try:
                import ujson as json
            except Exception:
                import json
        """),
        "<module>",
        at="except Exception:",
        mentions=("ImportError", "Exception"),
        setting="module",
    ),
]

PLANTS = MODIFIED_PLANTS + ADDED_PLANTS + MODULE_PLANTS

CLEAN_TWINS = [
    Case(
        "optional result checked before use",
        "unguarded_optional",
        EXISTING,
        EXISTING
        + src("""


            def user_email(users, uid):
                user = users.get(uid)
                if user is None:
                    return None
                return user.email
        """),
        "user_email",
        setting="added",
    ),
    Case(
        "new handler logs and re-raises",
        "except_swallowed",
        EXISTING,
        EXISTING
        + src("""


            def notify(client, msg, log):
                try:
                    client.send(msg)
                except SendError as exc:
                    log.warning("send failed: %s", exc)
                    raise
        """),
        "notify",
        setting="added",
    ),
    Case(
        "new function sets the name on every branch",
        "read_before_set",
        EXISTING,
        EXISTING
        + src("""


            def grade(score):
                if score >= 90:
                    letter = "A"
                else:
                    letter = "B"
                return letter
        """),
        "grade",
        setting="added",
    ),
    Case(
        "new function returns a new list",
        "state_mutated",
        EXISTING,
        EXISTING
        + src("""


            def with_total(rows):
                return [*rows, {"name": "total", "amount": sum(r["amount"] for r in rows)}]
        """),
        "with_total",
        setting="added",
    ),
    Case(
        "new class sets its own attributes",
        "state_mutated",
        EXISTING,
        EXISTING
        + src("""


            class Counter:
                def __init__(self, start):
                    self.value = start

                def bump(self):
                    self.value += 1
                    return self.value
        """),
        "Counter.__init__",
        setting="added",
    ),
    Case(
        "an attribute declared by annotation only",
        "state_mutated",
        src("""
            class C:
                def setup(self):
                    self.a = 1
        """),
        src("""
            class C:
                def setup(self):
                    self.a = 1
                    self.b: int
        """),
        "C.setup",
    ),
    Case(
        "a constructor sets a new attribute of its own",
        "state_mutated",
        src("""
            class C:
                def __init__(self, a):
                    self.a = a
        """),
        src("""
            class C:
                def __init__(self, a):
                    self.a = a
                    self.cache = {}
        """),
        "C.__init__",
    ),
    Case(
        "set and read inside the same loop body",
        "read_before_set",
        src("""
            def g(xs):
                out = 0
                for x in xs:
                    out = x
                return out
        """),
        src("""
            def g(xs, log):
                for x in xs:
                    out = x
                    log(out)
                return 0
        """),
        "g",
    ),
    Case(
        "a parameter gains a default",
        "default_changed",
        src("""
            def fetch(url, timeout):
                return http_get(url, timeout=timeout)
        """),
        src("""
            def fetch(url, timeout=None):
                return http_get(url, timeout=timeout)
        """),
        "fetch",
    ),
    Case(
        "a method sets an attribute of its own object",
        "state_mutated",
        src("""
            class Decoder:
                def decode(self, data):
                    return data.decode()
        """),
        src("""
            class Decoder:
                def decode(self, data):
                    self.seen_data = True
                    return data.decode()
        """),
        "Decoder.decode",
    ),
    Case(
        "an optional type named only in annotations, the body checks it",
        "unguarded_optional",
        EXISTING,
        EXISTING
        + src("""


            import typing as t

            V = t.TypeVar("V")


            @t.overload
            def convert(value: str, type: type[V] | None = None) -> V: ...


            def convert(value: str, type: type[V] | None = None) -> V | str:
                if type is None:
                    return value
                return type(value)
        """),
        "convert",
        setting="added",
    ),
    Case(
        "exports reordered",
        "export_changed",
        src("""
            __all__ = ["load", "save"]
        """),
        src("""
            __all__ = ["save", "load"]
        """),
        "<module>",
        setting="module",
    ),
    Case(
        "config key renamed where it is defined and read",
        "name_renamed_one_side",
        src("""
            CONFIG = {"max_items": 10}


            def limit():
                return CONFIG["max_items"]
        """),
        src("""
            CONFIG = {"maxItems": 10}


            def limit():
                return CONFIG["maxItems"]
        """),
        "<module>",
        setting="module",
    ),
    Case(
        "guard moved up, not removed",
        "guard_removed",
        src("""
            def total(cart, log):
                log.debug("total")
                if cart is None:
                    return 0
                return sum(item.price for item in cart.items)
        """),
        src("""
            def total(cart, log):
                if cart is None:
                    return 0
                log.debug("total")
                return sum(item.price for item in cart.items)
        """),
        "total",
    ),
    Case(
        "comparison written the other way round",
        "condition_changed",
        src("""
            def should_retry(retries, limit):
                if retries < limit:
                    return True
                return False
        """),
        src("""
            def should_retry(retries, limit):
                if limit > retries:
                    return True
                return False
        """),
        "should_retry",
    ),
    Case(
        "re-raised wrapped, not swallowed",
        "except_swallowed",
        src("""
            def save(record, store):
                try:
                    store.put(record)
                except StoreError:
                    raise
        """),
        src("""
            def save(record, store):
                try:
                    store.put(record)
                except StoreError as exc:
                    raise SaveFailed(record) from exc
        """),
        "save",
    ),
    Case(
        "same tuple, in parentheses",
        "return_changed",
        src("""
            def split_name(full):
                first, _, last = full.partition(" ")
                return first, last
        """),
        src("""
            def split_name(full):
                first, _, last = full.partition(" ")
                return (first, last)
        """),
        "split_name",
    ),
    Case(
        "assigned on every branch",
        "read_before_set",
        src("""
            def label(order):
                status = "new"
                if order.paid:
                    status = "paid"
                return status.upper()
        """),
        src("""
            def label(order):
                if order.paid:
                    status = "paid"
                else:
                    status = "new"
                return status.upper()
        """),
        "label",
    ),
    Case(
        "range with its default start written out",
        "loop_bounds_changed",
        src("""
            def pairs(items):
                out = []
                for i in range(len(items) - 1):
                    out.append((items[i], items[i + 1]))
                return out
        """),
        src("""
            def pairs(items):
                out = []
                for i in range(0, len(items) - 1):
                    out.append((items[i], items[i + 1]))
                return out
        """),
        "pairs",
    ),
    Case(
        "a sorted copy, the argument untouched",
        "state_mutated",
        src("""
            def top(scores, n):
                return sorted(scores, reverse=True)[:n]
        """),
        src("""
            def top(scores, n):
                ranked = sorted(scores, reverse=True)
                return ranked[:n]
        """),
        "top",
    ),
    Case(
        "key renamed in writer and reader",
        "name_renamed_one_side",
        src("""
            def to_row(user):
                return {"user_id": user.id}


            def from_row(row):
                return User(id=row["user_id"])
        """),
        src("""
            def to_row(user):
                return {"userId": user.id}


            def from_row(row):
                return User(id=row["userId"])
        """),
        "to_row",
    ),
]

PENDING_TWINS = [  # cuts that wait for a measurement before they go in: strict xfail until then
    Case(
        "a helper renamed everywhere, the condition otherwise the same",
        "condition_changed",
        src("""
            def _is_ready(job):
                return job.done


            def run(job):
                if _is_ready(job):
                    return job.result
                return None
        """),
        src("""
            def is_ready(job):
                return job.done


            def run(job):
                if is_ready(job):
                    return job.result
                return None
        """),
        "run",
    ),
]

NOISE = [
    Case(
        "a new local before an unchanged guard",
        "",
        src("""
            def f(flags):
                mode = 1
                if "r" in flags or mode:
                    return 1
                return 0
        """),
        src("""
            def f(flags):
                verbose = False
                mode = 1
                if "r" in flags or mode:
                    return 1
                return 0
        """),
        "f",
    ),
    Case(
        "module comments, docstring and import order edited",
        "",
        src('''
            """Orders."""
            import os
            import json

            LIMIT = 10  # items
        '''),
        src('''
            """Orders: read and write them."""
            import json
            import os

            # the most items one order holds
            LIMIT = 10
        '''),
        "<module>",
        setting="module",
    ),
    Case(
        "a clean function added",
        "",
        EXISTING,
        EXISTING
        + src("""


            def add(a, b):
                return a + b
        """),
        "add",
        setting="added",
    ),
    Case(
        "reformatted",
        "",
        src("""
            def add(a, b):
                return a+b
        """),
        src("""
            def add(a, b):
                return (
                    a + b
                )
        """),
        "add",
    ),
    Case(
        "a local renamed everywhere",
        "",
        src("""
            def double(x):
                tmp = x * 2
                return tmp
        """),
        src("""
            def double(x):
                doubled = x * 2
                return doubled
        """),
        "double",
    ),
    Case(
        "comment and docstring edited",
        "",
        src('''
            def area(w, h):
                """Area."""
                # width times height
                return w * h
        '''),
        src('''
            def area(w, h):
                """The rectangle's area, in square units."""
                # w * h, both in the same unit
                return w * h
        '''),
        "area",
    ),
    Case(
        "a log line added",
        "",
        src("""
            def ship(order, log):
                order.ship()
                return order.id
        """),
        src("""
            def ship(order, log):
                log.info("shipping %s", order.id)
                order.ship()
                return order.id
        """),
        "ship",
    ),
    Case(
        "a guard added",
        "",
        src("""
            def total(cart):
                return sum(item.price for item in cart.items)
        """),
        src("""
            def total(cart):
                if cart is None:
                    return 0
                return sum(item.price for item in cart.items)
        """),
        "total",
    ),
]


def _units(text: str) -> dict[str, str]:
    """Every function's qualname -> its AST dump without its docstring, and "<module>" -> the module's own statements
    (no defs, no classes, no docstring, imports in sorted order): what the fixtures check themselves against."""
    tree = ast.parse(text)
    top = [n for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    if top and ast.get_docstring(tree) is not None:
        top = top[1:]
    imports = sorted(ast.dump(n) for n in top if isinstance(n, (ast.Import, ast.ImportFrom)))
    out: dict[str, str] = {"<module>": "".join(imports) + "".join(ast.dump(n) for n in top if n not in imports)}

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                body = child.body[1:] if ast.get_docstring(child) is not None else child.body
                out[prefix + child.name] = ast.dump(ast.Module(body=[*body], type_ignores=[])) + ast.dump(child.args)
                walk(child, prefix + child.name + ".")
            elif isinstance(child, ast.ClassDef):
                walk(child, prefix + child.name + ".")

    walk(tree, "")
    return out


def plant(name: str) -> Case:
    (case,) = [c for c in PLANTS if c.name == name]
    return case


# ---------------------------------------------------------------------------------------------- the fixtures themselves


@pytest.mark.parametrize("case", PLANTS + CLEAN_TWINS + PENDING_TWINS + NOISE, ids=lambda c: c.name)
def test_fixture_is_what_it_says(case: Case) -> None:
    base, head = _units(case.base), _units(case.head)
    if case.setting == "added":
        assert case.symbol in head and case.symbol not in base, "an added symbol is on the head side only"
    else:
        assert case.symbol in base and case.symbol in head, "the symbol must be on both sides"
    if case in PLANTS:
        line_of(case.head, case.at)
        if case.setting != "added":
            assert base[case.symbol] != head[case.symbol], "a plant changes the unit's code"


def test_every_kind_has_a_plant() -> None:
    from code_intel.review.body_facts import KINDS

    assert {c.kind for c in PLANTS} == set(KINDS)
    assert {c.kind for c in CLEAN_TWINS} <= set(KINDS)


# ---------------------------------------------------------------------------------------------- the pass


@pytest.mark.parametrize("case", PLANTS, ids=lambda c: c.name)
def test_a_planted_bug_yields_its_fact_at_its_line(case: Case) -> None:
    facts = body_facts(PATH, case.base, case.head)
    want = line_of(case.head, case.at)
    hits = [f for f in facts if f.kind == case.kind and abs(f.line - want) <= LINE_SLACK]
    assert hits, f"no {case.kind} fact near head line {want}: {facts}"
    fact = hits[0]
    assert fact.path == PATH and fact.symbol == case.symbol
    assert fact.what.strip() and fact.risk.strip()
    for text in case.mentions:
        assert text in fact.what, f"{text!r} not quoted in {fact.what!r}"


@pytest.mark.parametrize("case", CLEAN_TWINS, ids=lambda c: c.name)
def test_the_same_edit_done_safely_does_not_yield_that_fact(case: Case) -> None:
    facts = body_facts(PATH, case.base, case.head)
    assert [f for f in facts if f.kind == case.kind] == []


@pytest.mark.parametrize("case", PENDING_TWINS, ids=lambda c: c.name)
def test_a_renamed_helper_alone_does_not_change_a_condition(case: Case) -> None:
    facts = body_facts(PATH, case.base, case.head)
    assert [f for f in facts if f.kind == case.kind] == []


@pytest.mark.parametrize("case", NOISE, ids=lambda c: c.name)
def test_an_edit_a_reader_need_not_check_yields_no_fact(case: Case) -> None:
    assert body_facts(PATH, case.base, case.head) == []


@pytest.mark.parametrize("case", ADDED_PLANTS, ids=lambda c: c.name)
def test_a_planted_bug_in_a_new_file_yields_its_fact(case: Case) -> None:
    """A whole new file is added code too: its functions get the head-only kinds (an empty base is a new file)."""
    for base in (None, ""):
        facts = body_facts(PATH, base, case.head)
        want = line_of(case.head, case.at)
        assert [f for f in facts if f.kind == case.kind and abs(f.line - want) <= LINE_SLACK], f"{base!r}: {facts}"


SAME_NAME_DEFS = src("""
    import typing as t


    @t.overload
    def conv(x: int) -> int: ...


    @t.overload
    def conv(x: str) -> str: ...


    def conv(x):
        if x is None:
            raise ValueError("none")
        return x


    class C:
        @property
        def size(self):
            return self._size

        @size.setter
        def size(self, value):
            if value < 0:
                raise ValueError("neg")
            self._size = value
""")


def test_overloads_and_a_property_setter_unchanged_yield_no_fact() -> None:
    """Definitions sharing one name (typing overloads, a getter and its setter) pair with their own counterpart."""
    assert body_facts(PATH, SAME_NAME_DEFS, SAME_NAME_DEFS) == []


def test_a_guard_removed_from_a_setter_is_stated_there_and_only_there() -> None:
    head = SAME_NAME_DEFS.replace('        if value < 0:\n            raise ValueError("neg")\n', "")
    assert head != SAME_NAME_DEFS
    facts = body_facts(PATH, SAME_NAME_DEFS, head)
    assert [(f.kind, f.symbol) for f in facts] == [("guard_removed", "C.size")]
    assert facts[0].line == line_of(head, "self._size = value")


def test_a_removed_guard_points_at_the_code_it_guarded_and_names_the_guard() -> None:
    case = plant("none check removed")
    (fact,) = [f for f in body_facts(PATH, case.base, case.head) if f.kind == "guard_removed"]
    assert fact.line == line_of(case.head, case.at)  # the first head statement at or after where the guard was
    assert fact.base_line == line_of(case.base, "if cart is None")


def test_facts_name_their_own_symbol_and_stay_inside_it() -> None:
    total, top = plant("none check removed"), plant("argument sorted in place")
    base = total.base + "\n\n" + top.base
    head = total.head + "\n\n" + top.head
    facts = body_facts(PATH, base, head)
    assert {f.symbol for f in facts} == {"total", "top"}
    for fact in facts:
        start = line_of(head, f"def {fact.symbol}(")
        end = start + {"total": 1, "top": 2}[fact.symbol]
        assert start <= fact.line <= end


def test_the_facts_are_sorted_and_typed() -> None:
    from code_intel.review.body_facts import KINDS, BodyFact

    three = [plant("none check removed"), plant("raise guard removed"), plant("and became or")]
    base = "\n\n".join(c.base for c in three)
    head = "\n\n".join(c.head for c in three)
    facts = body_facts(PATH, base, head)
    assert facts and all(isinstance(f, BodyFact) and f.kind in KINDS for f in facts)
    assert facts == sorted(facts, key=lambda f: (f.line, f.kind))


@pytest.mark.parametrize(
    ("base", "head"),
    [
        (MODIFIED_PLANTS[0].base, MODIFIED_PLANTS[0].base),  # unchanged
        (MODIFIED_PLANTS[0].base, None),  # the file was deleted
        (None, "def add(a, b):\n    return a + b\n"),  # a clean file added
        ("def f(:\n", MODIFIED_PLANTS[0].head),  # a side that does not parse
    ],
    ids=["unchanged", "deleted file", "clean file added", "unparsable side"],
)
def test_nothing_to_compare_yields_no_fact(base: str | None, head: str | None) -> None:
    assert body_facts(PATH, base, head) == []

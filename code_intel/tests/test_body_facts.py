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
from typing import Any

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

_WAIT = "\n\n\ndef wait(client):\n    return client.poll(TIMEOUT_S)\n"

VALUE_PLANTS = [  # module and class values beyond a top-level NAME = literal (constant_changed): module_value_changed
    Case(
        "annotated constant value changed",
        "module_value_changed",
        src("TIMEOUT_S: int = 30" + _WAIT),
        src("TIMEOUT_S: int = 5" + _WAIT),
        "<module>",
        at="TIMEOUT_S: int = 5",
        mentions=("30", "5"),
        setting="module",
    ),
    Case(
        "constant built by a call, its literal changed",
        "module_value_changed",
        src('import os\n\nTIMEOUT_S = float(os.environ.get("TIMEOUT_S", "30"))' + _WAIT),
        src('import os\n\nTIMEOUT_S = float(os.environ.get("TIMEOUT_S", "5"))' + _WAIT),
        "<module>",
        at='TIMEOUT_S = float(os.environ.get("TIMEOUT_S", "5"))',
        mentions=("30", "5"),
        setting="module",
    ),
    Case(
        "config item set at module level changed",
        "module_value_changed",
        src("""
            CONFIG = {}
            CONFIG["timeout_s"] = 30


            def wait(client):
                return client.poll(CONFIG["timeout_s"])
        """),
        src("""
            CONFIG = {}
            CONFIG["timeout_s"] = 5


            def wait(client):
                return client.poll(CONFIG["timeout_s"])
        """),
        "<module>",
        at='CONFIG["timeout_s"] = 5',
        mentions=("timeout_s", "30", "5"),
        setting="module",
    ),
    Case(
        "settings class default changed",
        "module_value_changed",
        src("""
            class Settings:
                timeout_s = 30
                retries = 3


            def wait(client):
                return client.poll(Settings.timeout_s)
        """),
        src("""
            class Settings:
                timeout_s = 5
                retries = 3


            def wait(client):
                return client.poll(Settings.timeout_s)
        """),
        "Settings",
        at="timeout_s = 5",
        mentions=("timeout_s", "30", "5"),
        setting="module",
    ),
    Case(
        "constant in a module-level import fallback changed",
        "module_value_changed",
        src("""
            try:
                import fastjson as json
                BATCH = 100
            except ImportError:
                import json
                BATCH = 10
        """),
        src("""
            try:
                import fastjson as json
                BATCH = 100
            except ImportError:
                import json
                BATCH = 0
        """),
        "<module>",
        at="BATCH = 0",
        mentions=("10", "0"),
        setting="module",
    ),
]

VALUE_TWINS = [  # module_value_changed (and constant_changed) must stay quiet on these
    Case(
        "an annotated constant re-annotated, its value the same",
        "module_value_changed",
        src("from typing import Final\n\nTIMEOUT_S: int = 30" + _WAIT),
        src("from typing import Final\n\nTIMEOUT_S: Final[int] = 30" + _WAIT),
        "<module>",
    ),
    Case(
        "a constant's call split over lines, the same call",
        "module_value_changed",
        src('import os\n\nTIMEOUT_S = float(os.environ.get("TIMEOUT_S", "30"))' + _WAIT),
        src('import os\n\nTIMEOUT_S = float(\n    os.environ.get("TIMEOUT_S", "30"),\n)' + _WAIT),
        "<module>",
    ),
    Case(
        "settings class attributes reordered, the values the same",
        "module_value_changed",
        src("""
            class Settings:
                timeout_s = 30
                retries = 3
        """),
        src("""
            class Settings:
                retries = 3
                timeout_s = 30
        """),
        "<module>",
    ),
    Case(
        "a new setting beside unchanged ones",
        "module_value_changed",
        src("""
            class Settings:
                timeout_s = 30
        """),
        src("""
            class Settings:
                timeout_s = 30
                retries: int = 3
        """),
        "<module>",
    ),
    Case(
        "a constant renamed everywhere, its value the same",
        "module_value_changed",
        src("TIMEOUT = 30\n\n\ndef wait(client):\n    return client.poll(TIMEOUT)\n"),
        src("TIMEOUT_S = 30" + _WAIT),
        "<module>",
    ),
]

MODULE_FACT_KINDS = ("import_time_effect", "module_value_changed", "constant_added", "import_retargeted")

_ORDERS = """
from shop.util import fmt


def label(order):
    return fmt(order.id)
"""

MODULE_FACT_PLANTS = [  # a modified file's module statements: base vs head; fact on "<module>"
    Case(
        "a new import-time call spread over lines",
        "import_time_effect",
        src(_ORDERS),
        src(
            _ORDERS
            + """

signals.connect(
    "order_paid",
    label,
    weak=False,
)
"""
        ),
        "<module>",
        at="signals.connect(",
        mentions=("signals.connect",),
        setting="module",
    ),
    Case(
        "an import-time call's arguments changed",
        "import_time_effect",
        src("import logging\n\nlogging.basicConfig(level=logging.INFO)\n" + _ORDERS),
        src("import logging\n\nlogging.basicConfig(level=logging.DEBUG)\n" + _ORDERS),
        "<module>",
        at="logging.basicConfig(level=logging.DEBUG)",
        mentions=("basicConfig",),
        setting="module",
    ),
    Case(
        "a new import-time call inside a module-level try",
        "import_time_effect",
        src("import locale\n" + _ORDERS),
        src("import locale\n\ntry:\n    locale.setlocale(locale.LC_ALL, '')\nexcept locale.Error:\n    pass\n" + _ORDERS),
        "<module>",
        at="locale.setlocale(locale.LC_ALL, '')",
        mentions=("setlocale",),
        setting="module",
    ),
    Case(
        "a new computed upper-case constant",
        "constant_added",
        src("import os\n" + _ORDERS),
        src('import os\n\nDEFAULT_TIMEOUT = float(os.environ.get("ORDERS_TIMEOUT", "30"))\n' + _ORDERS),
        "<module>",
        at="DEFAULT_TIMEOUT = float(",
        mentions=("DEFAULT_TIMEOUT",),
        setting="module",
    ),
    Case(
        "an import retargeted to another module",
        "import_retargeted",
        src("from json import dumps\n" + _ORDERS),
        src("from simplejson import dumps\n" + _ORDERS),
        "<module>",
        at="from simplejson import dumps",
        mentions=("dumps", "simplejson"),
        setting="module",
    ),
    Case(
        "a module import swapped under the same name",
        "import_retargeted",
        src("import json\n" + _ORDERS),
        src("import ujson as json\n" + _ORDERS),
        "<module>",
        at="import ujson as json",
        mentions=("ujson",),
        setting="module",
    ),
    Case(
        "an import fallback retargeted",
        "import_retargeted",
        src("try:\n    from fastjson import dumps\nexcept ImportError:\n    from json import dumps\n" + _ORDERS),
        src("try:\n    from fastjson import dumps\nexcept ImportError:\n    from simplejson import dumps\n" + _ORDERS),
        "<module>",
        at="from simplejson import dumps",
        mentions=("simplejson",),
        setting="module",
    ),
]

MODULE_FACT_NEW_FILE_PLANTS = [  # a new file (base None or ""): every module statement is new
    Case(
        "a new file registers a handler at import",
        "import_time_effect",
        "",
        src(_ORDERS + '\n\nsignals.connect("order_paid", label)\n'),
        "<module>",
        at='signals.connect("order_paid", label)',
        mentions=("signals.connect",),
        setting="module",
    ),
    Case(
        "a new file reads a required setting at import",
        "import_time_effect",
        "",
        src("import os\n\nos.environ['ORDERS_DB_URL']\n" + _ORDERS),
        "<module>",
        at="os.environ['ORDERS_DB_URL']",
        mentions=("ORDERS_DB_URL",),
        setting="module",
    ),
    Case(
        "a new file computes an upper-case constant",
        "constant_added",
        "",
        src('import os\n\nDEFAULT_TIMEOUT = float(os.environ.get("ORDERS_TIMEOUT", "30"))\n' + _ORDERS),
        "<module>",
        at="DEFAULT_TIMEOUT = float(",
        mentions=("DEFAULT_TIMEOUT",),
        setting="module",
    ),
]

MODULE_FACT_TWINS = [  # module edits a reader need not check: no module kind and no constant_changed
    Case(
        "an import-time call moved below a function",
        "",
        src("import logging\n\nlogging.basicConfig(level=logging.INFO)\n" + _ORDERS),
        src("import logging\n" + _ORDERS + "\n\nlogging.basicConfig(level=logging.INFO)\n"),
        "<module>",
    ),
    Case(
        "an import-time call split over lines, the same call",
        "",
        src("import logging\n\nlogging.basicConfig(level=logging.INFO, force=True)\n" + _ORDERS),
        src("import logging\n\nlogging.basicConfig(\n    level=logging.INFO,\n    force=True,\n)\n" + _ORDERS),
        "<module>",
    ),
    Case(
        "a script entry point added",
        "",
        src(_ORDERS),
        src(_ORDERS + '\n\nif __name__ == "__main__":\n    print(label(object()))\n'),
        "<module>",
    ),
    Case(
        "a new literal constant",
        "",
        src(_ORDERS),
        src("PAGE_SIZE = 50\n" + _ORDERS),
        "<module>",
    ),
    Case(
        "a new type variable",
        "",
        src("import typing as t\n" + _ORDERS),
        src('import typing as t\n\nT = t.TypeVar("T")\n' + _ORDERS),
        "<module>",
    ),
    Case(
        "a module logger added",
        "",
        src(_ORDERS),
        src("import logging\n\nLOG = logging.getLogger(__name__)\nlogger = logging.getLogger(__name__)\n" + _ORDERS),
        "<module>",
    ),
    Case(
        "a dunder set from a call",
        "",
        src(_ORDERS),
        src('from importlib import metadata\n\n__version__ = metadata.version("shop")\n' + _ORDERS),
        "<module>",
    ),
    Case(
        "an import made relative, the same module",
        "",
        src(_ORDERS),
        src(_ORDERS.replace("from shop.util import fmt", "from .util import fmt")),
        "<module>",
    ),
    Case(
        "imports reordered and one added",
        "",
        src("import os\nimport sys\n" + _ORDERS),
        src("import sys\nimport os\nimport json\n" + _ORDERS),
        "<module>",
    ),
    Case(
        "type-checking imports added",
        "",
        src(_ORDERS),
        src("from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.models import Order\n" + _ORDERS),
        "<module>",
    ),
]

MODULE_FACT_NEW_FILE_TWINS = [  # a new file whose module statements need no note
    Case(
        "a new file of imports, literal constants, a logger, a type variable and functions",
        "",
        "",
        src(
            "import logging\nimport typing as t\n\n__all__ = ['label']\nPAGE_SIZE = 50\nLOG = logging.getLogger(__name__)\n"
            'T = t.TypeVar("T")\n' + _ORDERS + '\n\nif __name__ == "__main__":\n    print(label(object()))\n'
        ),
        "<module>",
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


@pytest.mark.parametrize("case", PLANTS + CLEAN_TWINS + PENDING_TWINS + VALUE_TWINS + MODULE_FACT_TWINS + NOISE, ids=lambda c: c.name)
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

    planted = {c.kind for c in PLANTS}
    assert planted <= set(KINDS)
    assert set(KINDS) <= planted | {c.kind for c in VALUE_PLANTS + MODULE_FACT_PLANTS + MODULE_FACT_NEW_FILE_PLANTS}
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


@pytest.mark.parametrize("case", VALUE_PLANTS, ids=lambda c: c.name)
def test_pending_value_plant_is_what_it_says(case: Case) -> None:
    """Each changes one value: the head line it points at is new, and nothing else in the file moved."""
    want = line_of(case.head, case.at)
    assert case.at.strip() not in case.base
    base, head = case.base.splitlines(), case.head.splitlines()
    assert len(base) == len(head) and [n for n, (b, h) in enumerate(zip(base, head), 1) if b != h] == [want]


@pytest.mark.parametrize("case", VALUE_PLANTS, ids=lambda c: c.name)
def test_a_changed_module_or_class_value_yields_module_value_changed(case: Case) -> None:
    facts = body_facts(PATH, case.base, case.head)
    want = line_of(case.head, case.at)
    hits = [f for f in facts if f.kind == case.kind and abs(f.line - want) <= LINE_SLACK and f.symbol == case.symbol]
    assert hits, f"no {case.kind} fact on {case.symbol} near head line {want}: {facts}"
    for text in case.mentions:
        assert text in hits[0].what, f"{text!r} not quoted in {hits[0].what!r}"


@pytest.mark.parametrize("case", VALUE_TWINS, ids=lambda c: c.name)
def test_a_module_or_class_value_kept_yields_no_value_fact(case: Case) -> None:
    facts = body_facts(PATH, case.base, case.head)
    assert [f for f in facts if f.kind in ("constant_changed", "module_value_changed")] == []


def test_the_module_kinds_are_the_ones_the_switch_gates() -> None:
    """CODE_INTEL_REVIEW_MODULE_FACTS gates exactly these; constant_changed stays an in-symbol kind."""
    from code_intel.review.body_facts import KINDS, MODULE_KINDS

    assert frozenset(MODULE_KINDS) == frozenset(MODULE_FACT_KINDS) and set(MODULE_KINDS) <= set(KINDS)
    assert "constant_changed" not in MODULE_KINDS


def _module_facts(facts: list[Any]) -> list[Any]:
    return [f for f in facts if f.kind in (*MODULE_FACT_KINDS, "constant_changed")]


@pytest.mark.parametrize("case", MODULE_FACT_PLANTS + MODULE_FACT_NEW_FILE_PLANTS, ids=lambda c: c.name)
def test_module_statement_plant_is_what_it_says(case: Case) -> None:
    line_of(case.head, case.at)
    assert case.kind in MODULE_FACT_KINDS and case.symbol == "<module>"
    if case.base:
        assert _units(case.base)["<module>"] != _units(case.head)["<module>"], "a plant changes the module's statements"


@pytest.mark.parametrize("case", MODULE_FACT_PLANTS, ids=lambda c: c.name)
def test_a_new_or_changed_module_statement_yields_its_fact(case: Case) -> None:
    facts = body_facts(PATH, case.base, case.head)
    want = line_of(case.head, case.at)
    hits = [f for f in facts if f.kind == case.kind and abs(f.line - want) <= LINE_SLACK and f.symbol == "<module>"]
    assert hits, f"no {case.kind} fact near head line {want}: {facts}"
    assert hits[0].what.strip() and hits[0].risk.strip()
    for text in case.mentions:
        assert text in hits[0].what, f"{text!r} not quoted in {hits[0].what!r}"


@pytest.mark.parametrize("case", MODULE_FACT_NEW_FILE_PLANTS, ids=lambda c: c.name)
def test_a_module_statement_in_a_new_file_yields_its_fact(case: Case) -> None:
    want = line_of(case.head, case.at)
    for base in (None, ""):
        facts = body_facts(PATH, base, case.head)
        hits = [f for f in facts if f.kind == case.kind and abs(f.line - want) <= LINE_SLACK and f.symbol == "<module>"]
        assert hits, f"{base!r}: no {case.kind} fact near head line {want}: {facts}"
        for text in case.mentions:
            assert text in hits[0].what, f"{text!r} not quoted in {hits[0].what!r}"


@pytest.mark.parametrize("case", MODULE_FACT_TWINS, ids=lambda c: c.name)
def test_a_module_edit_a_reader_need_not_check_yields_no_module_fact(case: Case) -> None:
    assert _module_facts(body_facts(PATH, case.base, case.head)) == []


@pytest.mark.parametrize("case", MODULE_FACT_NEW_FILE_TWINS, ids=lambda c: c.name)
def test_a_new_file_of_quiet_module_statements_yields_no_module_fact(case: Case) -> None:
    for base in (None, ""):
        assert _module_facts(body_facts(PATH, base, case.head)) == [], repr(base)


MOVES_PENDING = "typing / typing_extensions / collections.abc are one home for a name (follow-up to the first cut)"

TYPING_MOVES = [  # the same name from another of its standard homes: a modernisation, not another object
    ("from typing import Callable, Sequence\n", "from collections.abc import Callable, Sequence\n"),
    ("from typing_extensions import Protocol\n", "from typing import Protocol\n"),
    ("import typing\nfrom typing import Iterator\n", "import typing\nfrom collections.abc import Iterator\n"),
]


@pytest.mark.parametrize(("base", "head"), TYPING_MOVES, ids=["typing-to-abc", "extensions-to-typing", "one-of-two"])
def test_a_name_moved_between_its_standard_homes_is_no_retarget(base: str, head: str) -> None:
    facts = body_facts(PATH, src(base + _ORDERS), src(head + _ORDERS))
    assert [f for f in facts if f.kind == "import_retargeted"] == []


_CONNECT_A = 'signals.connect("order_paid", label)\n'
_CONNECT_B = 'signals.connect("order_refunded", label)\n'


def test_a_new_call_beside_an_unchanged_one_of_the_same_callee_is_new() -> None:
    base = src(_ORDERS + "\n\n" + _CONNECT_A)
    head = src(_ORDERS + "\n\n" + _CONNECT_A + _CONNECT_B)
    want = line_of(head, "order_refunded")
    (fact,) = [f for f in body_facts(PATH, base, head) if f.kind == "import_time_effect"]
    assert fact.line == want and fact.base_line is None
    assert "new" in fact.what and "the base ran" not in fact.what


def test_a_changed_call_names_the_base_call_it_replaced() -> None:
    base = src("import logging\n\nlogging.basicConfig(level=logging.INFO)\n" + _ORDERS)
    head = src("import logging\n\nlogging.basicConfig(level=logging.DEBUG)\n" + _ORDERS)
    (fact,) = [f for f in body_facts(PATH, base, head) if f.kind == "import_time_effect"]
    assert fact.base_line == line_of(base, "basicConfig") and "logging.INFO" in fact.what and "logging.DEBUG" in fact.what


# -- cuts measured on clean public commits (cq-modequiv-f33f6ba): each twin goes quiet, each guard keeps its fact --------

CUT_TWINS = [  # (name, path, base, head): no module kind may fire
    ("a type alias modernised", PATH, "from typing import Tuple\n\nSpan = Tuple[int, int]\n", "Span = tuple[int, int]\n"),
    ("a union alias rewritten with |", PATH, "from typing import Union\n\nValue = Union[int, str]\n", "Value = int | str\n"),
    ("an alias narrowed to another type", PATH, "Headers = MutableMapping[str, str]\n", "Headers = Mapping[str, str]\n"),
    (
        "a typing maker from its other home",
        PATH,
        "import typing_extensions as te\n\nP = te.ParamSpec('P')\n",
        "import typing as t\n\nP = t.ParamSpec('P')\n",
    ),
    (
        "a packaging call changed",
        "setup.py",
        "import sys\n\nfrom setuptools import setup\n\nsetup(name='shop', version='1.0')\n",
        "import sys\n\nfrom setuptools import setup\n\nif sys.version_info < (3, 10):\n    sys.stderr.write('3.10 or later')\n\nsetup(name='shop', version='1.1')\n",
    ),
    ("a new pattern compiled from a literal", PATH, "import re\n", "import re\n\nTOKEN = re.compile(r'[a-z]+')\n"),
    (
        "a new set built from this module's own names",
        PATH,
        "LOW = (1, 2)\nHIGH = (8, 9)\n",
        "LOW = (1, 2)\nHIGH = (8, 9)\nEDGES = frozenset(LOW + HIGH)\n",
    ),
    ("a new string built from builtins over a range", PATH, "", "SAFE = ''.join(chr(i) for i in range(32, 127) if i not in (34, 60))\n"),
    (
        "a forward-reference alias modernised",
        PATH,
        "from typing import Dict\n\nRegionMap = Dict['Layout', Region]\n",
        "RegionMap = dict['Layout', Region]\n",
    ),
    (
        "a literal alias made optional with |",
        PATH,
        "from typing import Literal, Optional\n\nMode = Optional[Literal['r', 'w']]\n",
        "from typing import Literal\n\nMode = Literal['r', 'w'] | None\n",
    ),
]

CUT_GUARDS = [  # (name, path, kind, base, head, marker): the same shapes reading a runtime value keep their fact
    (
        "a module alias swapped to another class",
        PATH,
        "module_value_changed",
        "DEFAULT_CLIENT = Client\n",
        "DEFAULT_CLIENT = AsyncClient\n",
        "AsyncClient",
    ),
    ("a module map emptied", PATH, "module_value_changed", "ERRORS = {Timeout: ReadTimeout}\n", "ERRORS = {}\n", "ERRORS = {}"),
    (
        "a type alias turned into a runtime value",
        PATH,
        "module_value_changed",
        "Handler = Callable[[int], None]\n",
        "Handler = make_handler()\n",
        "make_handler()",
    ),
    (
        "an import-time call in a helper next to setup.py",
        "setup_helpers.py",
        "import_time_effect",
        "import sys\n",
        "import sys\n\nsys.stderr.write('Python 3.10 or later is needed')\n",
        "sys.stderr.write(",
    ),
    (
        "a new constant read from another module",
        PATH,
        "constant_added",
        "from shop import config\n",
        "from shop import config\n\nLIMITS = config.load_limits()\n",
        "LIMITS = config",
    ),
    (
        "a new constant built from another module's setting",
        PATH,
        "constant_added",
        "from shop import settings\n",
        "from shop import settings\n\nORDERS_URL = settings.HOST + '/orders'\n",
        "ORDERS_URL =",
    ),
    (
        "a new constant read from the environment",
        PATH,
        "constant_added",
        "import os\n",
        "import os\n\nDB_URL = os.environ['ORDERS_DB_URL']\n",
        "DB_URL =",
    ),
    # cut 1 must not read a runtime lookup or a flag combination as a type: these keep module_value_changed
    (
        "an environment variable renamed",
        PATH,
        "module_value_changed",
        "import os\n\nDB_URL = os.environ['DB_URL']\n",
        "import os\n\nDB_URL = os.environ['DATABASE_URL']\n",
        "DATABASE_URL",
    ),
    (
        "a config key renamed",
        PATH,
        "module_value_changed",
        "TIMEOUT = CONFIG['timeout']\n",
        "TIMEOUT = CONFIG['read_timeout']\n",
        "read_timeout",
    ),
    (
        "a settings item switched",
        PATH,
        "module_value_changed",
        "from shop import settings\n\nHOST = settings.HOSTS['eu']\n",
        "from shop import settings\n\nHOST = settings.HOSTS['us']\n",
        "HOSTS['us']",
    ),
    (
        "regex flags changed",
        PATH,
        "module_value_changed",
        "import re\n\nFLAGS = re.I | re.M\n",
        "import re\n\nFLAGS = re.I | re.S\n",
        "re.S",
    ),
    (
        "a permission combination changed",
        PATH,
        "module_value_changed",
        "DEFAULT = Perm.READ | Perm.WRITE\n",
        "DEFAULT = Perm.READ | Perm.ADMIN\n",
        "Perm.ADMIN",
    ),
    # cut 3 must count a call to this module's own function as reading outside: it can read anything
    (
        "a new constant from a local loader",
        PATH,
        "constant_added",
        "import os\n\n\ndef _load():\n    return os.environ.get('LIMIT', '1')\n",
        "import os\n\n\ndef _load():\n    return os.environ.get('LIMIT', '1')\n\n\nLIMIT = int(_load())\n",
        "LIMIT = int(",
    ),
    (
        "a new constant from this file's location",
        PATH,
        "constant_added",
        "from pathlib import Path\n",
        "from pathlib import Path\n\nHERE = Path(__file__).parent\n",
        "HERE =",
    ),
]


@pytest.mark.parametrize(("name", "path", "base", "head"), CUT_TWINS, ids=[c[0] for c in CUT_TWINS])
def test_a_noise_shape_from_clean_commits_yields_no_module_fact(name: str, path: str, base: str, head: str) -> None:
    facts = [f for f in body_facts(path, base or None, head) if f.kind in MODULE_FACT_KINDS]
    assert facts == []


@pytest.mark.parametrize(("name", "path", "kind", "base", "head", "marker"), CUT_GUARDS, ids=[c[0] for c in CUT_GUARDS])
def test_a_runtime_value_beside_a_cut_keeps_its_fact(name: str, path: str, kind: str, base: str, head: str, marker: str) -> None:
    want = line_of(head, marker)
    assert [f for f in body_facts(path, base, head) if f.kind == kind and f.line == want]


def test_an_enum_member_looked_up_by_name_keeps_its_fact() -> None:
    base, head = "DEFAULT_COLOR = Color['RED']\n", "DEFAULT_COLOR = Color['BLUE']\n"
    assert [f for f in body_facts(PATH, base, head) if f.kind == "module_value_changed" and f.line == 1]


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

"""Scoring for agent A/B tasks: set precision / recall / F1 over ``file:symbol`` items.

An item is ``<path relative to the repo root>:<qualified name>``, for example
``src/click/core.py:Context.invoke``. Code at module level is ``<path>:<module>``.

Two match levels are reported:

* **strict**: same path and same qualified name, after light normalisation (whitespace, backticks, ``()``,
  a leading ``./``, a ``::`` or ``#`` separator, a dotted module prefix such as ``click.core.Context.invoke``).
* **lenient** (the headline): strict, plus a bare last name (``invoke``) counts for a truth item in the same file
  when exactly one truth item in that file ends with that name.

The localization metrics (``loc``: func@k, recall@10, MRR, site precision and recall) are strict: they follow the
A11R-2 registry, which reads every arm in the gold's own convention, never more leniently.

Overloads (BEAT_SOTA A11, frozen 2026-12-16 before any multi-language run): an item may carry parameter types,
``Counter.java:Counter.add(String)``. A truth item that names them matches only a prediction naming the same types
(parameter names, annotations, ``final`` and package prefixes dropped; empty ``()`` names none). A truth item without
them matches on the name, as before. Gold names the types only where the name is overloaded in its file.

Matching is one-to-one: each truth item is matched at most once, and duplicate predictions collapse.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field

_SEP_RE = re.compile(r"::|#")
# `path[:line]` then a separator, then the symbol. Other languages spell a member differently, and every spelling must
# reach `Type.member`: Rust `Searcher::search_path` and `<impl Sink for Bar>::matched`, Go `(*Mux).Get`, Java
# `Parser#parse`. Without this, `mod.rs:Searcher::search_path` was read as the path `mod.rs:Searcher`.
_PATH_SYM_RE = re.compile(r"^(?P<path>[^:]*?\.[A-Za-z0-9]{1,5})(?P<line>:\d+)?(?:::|:|#)(?P<sym>.+)$")
_GO_RECV_RE = re.compile(r"\(\s*\*?\s*([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\)\.")
_RUST_AS_RE = re.compile(r"<\s*([A-Za-z_][\w:]*)(?:<[^<>]*>)?\s+as\s+[^<>]+(?:<[^<>]*>)?\s*>")  # <StandardSink as Sink>
_RUST_IMPL_RE = re.compile(r"<impl(?:\s*<[^>]*>)?(?:\s+[^<>]+?\s+for)?\s+([A-Za-z_][\w:]*)(?:<[^<>]*>)?\s*>")


def _normalise_member_syntax(s: str) -> str:
    m = _PATH_SYM_RE.match(s)
    if not m or m["sym"].strip().isdigit():
        return s
    sym = _RUST_AS_RE.sub(lambda x: x.group(1).split("::")[-1], m["sym"])
    sym = _RUST_IMPL_RE.sub(lambda x: x.group(1).split("::")[-1], sym)
    sym = _GO_RECV_RE.sub(r"\1.", sym)
    sym = sym.replace("::", ".").replace("#", ".")
    return f"{m['path']}{m['line'] or ''}:{sym}"


@dataclass(frozen=True)
class Item:
    path: str
    symbol: str  # qualified name inside the file, e.g. "Context.invoke"; "<module>" for module level
    sig: str = ""  # parameter types, "String,int", when the item names an overload

    def key(self) -> str:
        return f"{self.path}:{self.symbol}" + (f"({self.sig})" if self.sig else "")


@dataclass
class Score:
    tp: int
    fp: int
    fn: int
    precision: float
    recall: float
    f1: float
    matched: list[str] = field(default_factory=list)
    false_pos: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


# languages whose file is named after the type it holds (Table1.java holds class Table1): the stem is not a module
_TYPE_FILE_EXTS = (".java", ".kt", ".scala", ".cs")


def _module_parts(path: str) -> list[str]:
    """``src/click/core.py`` -> ``["src", "click", "core"]``. In Java (and Kotlin, Scala, C#) only the package
    directories: stripping the stem as well turned the constructor ``Table1.Table1`` into the class ``Table1``, two
    items the A11 gold (A11R-2) keeps apart."""
    p = path[:-3] if path.endswith(".py") else path.rsplit(".", 1)[0]
    parts = [x for x in p.split("/") if x]
    if parts and (parts[-1] == "__init__" or path.endswith(_TYPE_FILE_EXTS)):
        parts = parts[:-1]
    return parts


_TOP_COMMA_RE = re.compile(r",(?![^<>()\[\]]*[>)\]])")  # a comma outside <...>, (...) and [...]


def _cut_signature(item: str) -> tuple[str, str]:
    """``C.java:Counter.add(String s)`` -> (``C.java:Counter.add``, ``String``): the trailing parameter list, cut off
    before the item is split at ``:`` (``get(key: string)`` has one). Go's ``(*Mux).Get`` does not end the item."""
    if not item.endswith(")"):
        return item, ""
    depth = 0
    for i in range(len(item) - 1, -1, -1):
        depth += {")": 1, "(": -1}.get(item[i], 0)
        if depth == 0:
            break
    head = item[:i]
    if depth or not head or head.endswith(":"):
        return item, ""
    typer = _rust_param_type if head.split(":", 1)[0].endswith(".rs") else _param_type
    return head, ",".join(filter(None, map(typer, _TOP_COMMA_RE.split(item[i + 1 : -1]))))


_RUST_SELF_RE = re.compile(r"^&?\s*(?:'\w+\s+)?(?:mut\s+)?self\b")  # self, &self, &'a mut self, self: Box<Self>
_RUST_NAME_RE = re.compile(r"^\s*(?:mut\s+)?[A-Za-z_]\w*\s*:(?!:)")  # `mut key:`, but not a path's `std::`


def _rust_param_type(param: str) -> str:
    """A Rust parameter's type, as the gold spells it: Rust source always writes ``name: Type``, so a parameter
    written without a name is all type (``&'static str`` -> ``&'staticstr``, not the Java reading ``&'static``),
    and the receiver is not one of the overload's types (``&mut self`` -> nothing)."""
    p = param.strip()
    if _RUST_SELF_RE.match(p):
        return ""
    p = _RUST_NAME_RE.sub("", p, count=1)
    p = re.sub(r"\b(?:[a-z_]\w*::)+(?=[A-Za-z_])", "", p)  # std::string::String -> String, as Java drops packages
    return re.sub(r"\s+", "", p)


def _param_type(param: str) -> str:
    """One parameter's type, spelled the same way whoever wrote it: ``final java.lang.String s`` -> ``String``,
    ``s: string`` -> ``string``, ``Map<String, Integer> m`` -> ``Map<String,Integer>``."""
    p = re.sub(r"@[\w.]+(\([^)]*\))?|\bfinal\b", " ", param).strip()
    if ":" in p:  # TypeScript, Kotlin, Rust, Python: name: Type
        p = p.split(":", 1)[1]
    elif re.search(r"\S\s+[A-Za-z_]\w*$", p):  # Java, C#: Type name
        p = re.sub(r"\s+[A-Za-z_]\w*$", "", p)
    p = re.sub(r"\b(?:[a-z_]\w*\.)+(?=[A-Z])", "", p)  # java.util.Map -> Map
    return re.sub(r"\s+", "", p)


def _clean_symbol(sym: str, path: str) -> str:
    s = sym.strip().strip("`'\" ").rstrip(")").rstrip("(")
    s = s.replace("()", "")
    s = re.sub(r"\(.*$", "", s)  # drop a signature
    s = s.strip(". ")
    if s in {"", "<module>", "module", "<toplevel>", "__module__"}:
        return "<module>" if s else ""
    # strip a dotted module prefix (click.core.Context.invoke -> Context.invoke)
    mod = _module_parts(path)
    parts = s.split(".")
    for start in range(len(mod)):
        prefix = mod[start:]
        if len(parts) > len(prefix) and parts[: len(prefix)] == prefix:
            parts = parts[len(prefix) :]
            break
    return ".".join(parts)


def parse_item(raw: str, repo_files: Iterable[str] | None = None) -> Item | None:
    """Parse one ``path:symbol`` string. ``repo_files`` (relative paths) lets absolute or prefixed paths map back."""
    if not isinstance(raw, str):
        return None
    s, sig = _cut_signature(raw.strip().strip("`'\" "))
    if not s:
        return None
    s = _SEP_RE.sub(":", _normalise_member_syntax(s))
    if ":" not in s:
        return None
    path, sym = s.rsplit(":", 1)
    # "path:123:Symbol" or "path:Symbol:123": drop line numbers
    if sym.strip().isdigit():
        if ":" in path:
            path, sym = path.rsplit(":", 1)
        else:
            return None
    if ":" in path:
        head, maybe_line = path.rsplit(":", 1)
        if maybe_line.strip().isdigit():
            path = head
    path = path.strip().strip("`'\" ")
    while path.startswith("./"):
        path = path[2:]
    if repo_files is not None:
        files = repo_files if isinstance(repo_files, (set, frozenset)) else set(repo_files)
        if path not in files:
            best = None
            for f in files:  # the longest repo path the answer's path ends with
                if (path.endswith("/" + f) or path == f) and (best is None or len(f) > len(best)):
                    best = f
            if best is not None:
                path = best
            else:  # a shortened path ("click/core.py") maps only if exactly one repo file ends with it
                tails = [f for f in files if f.endswith("/" + path)]
                if len(tails) == 1:
                    path = tails[0]
    symbol = _clean_symbol(sym, path)
    if not symbol:
        return None
    return Item(path=path, symbol=symbol, sig=sig)


def loc_metrics(preds: list[Item], truth: list[Item], k_all: int = 10, gold_files: Iterable[str] | None = None) -> dict:
    """Localization on a RANKED answer, scored the way the retrieval tier is (LocAgent's rule), so the agent tier and
    the retrieval tier report the same numbers.

    func@k / file@k: every gold function (file) is among the first k predictions (distinct files, in answer order),
    with gold capped at k. all_gold@K: every gold item in the first K, uncapped (a change task must find every site).
    mrr: 1 / rank of the first correct prediction. cover_n: how many results it takes to cover every gold item (None
    when they never are). site_precision / site_recall: over the whole answer.

    ``gold_files`` (default: the truth items' files) also holds files whose change no function owns. A metric whose
    gold set is empty is None (not applicable: left out of every mean), never 1.0: a change no function owns would
    otherwise score func@1 = 1 for any answer (codex-sota's A11 probe, 14:13)."""
    files = list(dict.fromkeys(p.path for p in preds))
    gold = set(gold_files) if gold_files is not None else {t.path for t in truth}
    file_at = {f"file@{k}": _all_found(len(gold & set(files[:k])), len(gold), k) if gold else None for k in (1, 5)}
    return {
        **_func_metrics(preds, truth, k_all),
        **file_at,
        "k_all": k_all,
        "file_recall": _share(len(gold & set(files)), len(gold)) if gold else None,
    }


_FUNC_KEYS = ("func@1", "func@5", "func@10", "all_gold", "recall@10", "mrr", "cover_n", "site_precision", "site_recall")


def _func_metrics(preds: list[Item], truth: list[Item], k_all: int) -> dict:
    """The function-level metrics of loc_metrics; all None when no function is gold. Matching is STRICT, as the A11R-2
    registry reads every arm (proof.py: "never more leniently"): a bare name credited the class ``Font.java:Font`` for
    the constructor ``Font.java:Font.Font`` (ci-repos-code's a1c4804 audit, arm R on dhatim__fastexcel-241)."""
    if not truth:
        return dict.fromkeys(_FUNC_KEYS)
    found = [_match(preds[:n], truth, lenient=False).tp for n in range(len(preds) + 1)]  # gold items in the first n

    def hits(k: int) -> int:
        return found[min(k, len(preds))]

    first = _first_rank(found, 1)
    full = _match(preds, truth, lenient=False)
    return {
        **{f"func@{k}": _all_found(hits(k), len(truth), k) for k in (1, 5, 10)},
        "all_gold": float(hits(k_all) == len(truth)),
        "recall@10": _share(hits(10), len(truth)),
        "mrr": round(1.0 / first, 4) if first else 0.0,
        "cover_n": _first_rank(found, len(truth)),
        "site_precision": full.precision,
        "site_recall": full.recall,
    }


def _all_found(found: int, gold: int, k: int) -> float:
    """LocAgent's @k rule: every gold item is in the first k, with gold capped at k."""
    return float(found >= min(gold, k))


def _share(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 1.0


def _first_rank(found: list[int], need: int) -> int | None:
    """The fewest results that hold `need` gold items (`found[n]` = gold items in the first n), or None."""
    return next((n for n, f in enumerate(found) if f >= need), None)


def score_items(
    pred_raw: Iterable[str],
    truth_raw: Iterable[str],
    repo_files: Iterable[str] | None = None,
    k: int | None = None,
    loc_k: int | None = None,
    gold_files: Iterable[str] | None = None,
) -> dict:
    """Return ``{"strict": Score, "lenient": Score, ...}`` as plain dicts.

    With ``k`` (ranked tasks such as impact), also ``"at_k"``: the lenient score of the first ``k`` distinct parsed
    predictions against the full truth (F1@k, as in fixed-k impact grading: a longer, better list is not punished
    for its tail), plus ``recall_norm`` = hits / min(k, |truth|).
    """
    truth = _parse_truth(truth_raw)
    preds, unparsed = _parse_answer(pred_raw, set(repo_files) if repo_files is not None else None)
    out = {
        "strict": _match(preds, truth, lenient=False).as_dict(),
        "lenient": _match(preds, truth, lenient=True).as_dict(),
        "n_pred": len(preds),
        "n_pred_unparsed": unparsed,
        "n_truth": len(truth),
    }
    if k:
        at = _match(preds[:k], truth, lenient=True).as_dict()
        at["k"] = k
        at["recall_norm"] = round(at["tp"] / min(k, len(truth)), 4) if truth else 1.0
        out["at_k"] = at
    if loc_k:
        out["loc"] = loc_metrics(preds, truth, loc_k, gold_files)
    return out


def _parse_truth(raw: Iterable[str]) -> list[Item]:
    """The distinct truth items; one that does not parse is a bug in the task, not a miss."""
    items = []
    for t in raw:
        it = parse_item(t)
        if it is None:
            raise ValueError(f"bad truth item: {t!r}")
        items.append(it)
    return _first_of_each(items)


def _parse_answer(raw: Iterable[str], files: set[str] | None) -> tuple[list[Item], int]:
    """The answer's distinct items in its order, and how many entries did not parse."""
    parsed = [parse_item(p, files) for p in raw]
    return _first_of_each([it for it in parsed if it is not None]), sum(it is None for it in parsed)


def _first_of_each(items: list[Item]) -> list[Item]:
    """Items in order, a repeat of an earlier key dropped (a ranked answer keeps the rank of its first mention)."""
    first: dict[str, Item] = {}
    for it in items:
        first.setdefault(it.key(), it)
    return list(first.values())


def _same(t: Item, p: Item) -> bool:
    """Strict identity: same file, the same qualified name up to a dotted prefix, and the truth's overload if it
    names one."""
    names = t.symbol == p.symbol or any(a.endswith("." + b) and "." in b for a, b in ((t.symbol, p.symbol), (p.symbol, t.symbol)))
    return t.path == p.path and names and t.sig in ("", p.sig)


def _match(preds: list[Item], truth: list[Item], lenient: bool) -> Score:
    unmatched = {t.key(): t for t in truth}
    matched, fps = [], []
    # exact and suffix (dotted) matches first, so lenient bare names cannot steal them
    deferred = []
    for p in preds:
        hit = None
        for k, t in unmatched.items():
            if _same(t, p):
                hit = k
                break
        if hit is not None:
            matched.append(p.key())
            del unmatched[hit]
        else:
            deferred.append(p)
    for p in deferred:
        hit = None
        if lenient and "." not in p.symbol:
            cands = [k for k, t in unmatched.items() if t.path == p.path and t.symbol.split(".")[-1] == p.symbol and t.sig in ("", p.sig)]
            same_file_all = [t for t in truth if t.path == p.path and t.symbol.split(".")[-1] == p.symbol]
            if len(cands) == 1 and len(same_file_all) == 1:
                hit = cands[0]
        if hit is not None:
            matched.append(p.key())
            del unmatched[hit]
        else:
            fps.append(p.key())
    tp, fp, fn = len(matched), len(fps), len(unmatched)
    if not truth and not preds:
        prec = rec = f1 = 1.0
    else:
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 1.0
        f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
    return Score(tp, fp, fn, round(prec, 4), round(rec, 4), round(f1, 4), matched, fps, sorted(unmatched))


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*\n(.*?)```", re.DOTALL)


def extract_answer(text: str) -> tuple[list[str] | None, str]:
    """Pull the agent's answer list from its final message.

    Looks for the LAST fenced JSON block (or, failing that, the last ``{...}`` / ``[...]`` that parses) holding
    ``{"answer": [...]}`` or a bare list. Returns ``(items or None, how)``.
    """
    if not text:
        return None, "empty"
    candidates = [m.group(1) for m in _FENCE_RE.finditer(text)]
    for blob in reversed(candidates):
        got = _from_json(blob)
        if got is not None:
            return got, "fenced"
    # unfenced: scan for the last balanced JSON object / array
    for opener, closer in (("{", "}"), ("[", "]")):
        end = text.rfind(closer)
        while end != -1:
            start = text.rfind(opener, 0, end)
            while start != -1:
                got = _from_json(text[start : end + 1])
                if got is not None:
                    return got, "bare"
                start = text.rfind(opener, 0, start)
            end = text.rfind(closer, 0, end)
    return None, "no-json"


def _from_json(blob: str) -> list[str] | None:
    try:
        obj = json.loads(blob)
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(obj, dict):
        for k in ("answer", "answers", "items", "result"):
            if k in obj and isinstance(obj[k], list):
                obj = obj[k]
                break
        else:
            return None
    if isinstance(obj, list) and all(isinstance(x, str) for x in obj):
        return list(obj)
    return None

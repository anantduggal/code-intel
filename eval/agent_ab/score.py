"""Scoring for agent A/B tasks: set precision / recall / F1 over ``file:symbol`` items.

An item is ``<path relative to the repo root>:<qualified name>``, for example
``src/click/core.py:Context.invoke``. Code at module level is ``<path>:<module>``.

Two match levels are reported:

* **strict**: same path and same qualified name, after light normalisation (whitespace, backticks, ``()``,
  a leading ``./``, a ``::`` or ``#`` separator, a dotted module prefix such as ``click.core.Context.invoke``).
* **lenient** (the headline): strict, plus a bare last name (``invoke``) counts for a truth item in the same file
  when exactly one truth item in that file ends with that name.

Matching is one-to-one: each truth item is matched at most once, and duplicate predictions collapse.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field

_SEP_RE = re.compile(r"::|#")


@dataclass(frozen=True)
class Item:
    path: str
    symbol: str  # qualified name inside the file, e.g. "Context.invoke"; "<module>" for module level

    def key(self) -> str:
        return f"{self.path}:{self.symbol}"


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


def _module_parts(path: str) -> list[str]:
    """``src/click/core.py`` -> ``["src", "click", "core"]``."""
    p = path[:-3] if path.endswith(".py") else path.rsplit(".", 1)[0]
    parts = [x for x in p.split("/") if x]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return parts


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
            parts = parts[len(prefix):]
            break
    return ".".join(parts)


def parse_item(raw: str, repo_files: Iterable[str] | None = None) -> Item | None:
    """Parse one ``path:symbol`` string. ``repo_files`` (relative paths) lets absolute or prefixed paths map back."""
    if not isinstance(raw, str):
        return None
    s = raw.strip().strip("`'\" ")
    if not s:
        return None
    s = _SEP_RE.sub(":", s)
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
            for f in files:
                if path.endswith("/" + f) or path == f:
                    if best is None or len(f) > len(best):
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
    return Item(path=path, symbol=symbol)


def score_items(pred_raw: Iterable[str], truth_raw: Iterable[str], repo_files: Iterable[str] | None = None,
                k: int | None = None) -> dict:
    """Return ``{"strict": Score, "lenient": Score, ...}`` as plain dicts.

    With ``k`` (ranked tasks such as impact), also ``"at_k"``: the lenient score of the first ``k`` distinct parsed
    predictions against the full truth (F1@k, as in fixed-k impact grading: a longer, better list is not punished
    for its tail), plus ``recall_norm`` = hits / min(k, |truth|).
    """
    files = set(repo_files) if repo_files is not None else None
    truth = []
    seen_t = set()
    for t in truth_raw:
        it = parse_item(t)
        if it is None:
            raise ValueError(f"bad truth item: {t!r}")
        if it.key() not in seen_t:
            seen_t.add(it.key())
            truth.append(it)
    preds: list[Item] = []
    seen_p: set[str] = set()
    unparsed = 0
    for p in pred_raw:
        it = parse_item(p, files)
        if it is None:
            unparsed += 1
            continue
        if it.key() not in seen_p:
            seen_p.add(it.key())
            preds.append(it)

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
    return out


def _match(preds: list[Item], truth: list[Item], lenient: bool) -> Score:
    unmatched = {t.key(): t for t in truth}
    matched, fps = [], []
    # exact and suffix (dotted) matches first, so lenient bare names cannot steal them
    deferred = []
    for p in preds:
        hit = None
        for k, t in unmatched.items():
            if t.path == p.path and (t.symbol == p.symbol or (t.symbol.endswith("." + p.symbol) and "." in p.symbol)
                                     or (p.symbol.endswith("." + t.symbol) and "." in t.symbol)):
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
            cands = [k for k, t in unmatched.items() if t.path == p.path and t.symbol.split(".")[-1] == p.symbol]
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


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*\n(.*?)```", re.S)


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

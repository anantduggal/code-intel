# 0168. A value without a type can be each class that has what the code uses on it

**Status:** Accepted.

## Context

```python
def pay(cart):
    cart.clear()
    return cart.total()
```

Nothing says what `cart` is, so neither call had a link, and the callers of `Cart.total` did not name `pay`. More than half of the
parameters have no type in 54 of the 157 pure Python packages that are downloaded most. In three of them (Pygments, botocore, fsspec)
1,102 calls stand on such a parameter, or on a field that is set from one.

A match on the name alone was no answer: every class has a `get`.

## Decision

**What the code does with the value says what it can be.** A class can stand there when it has every attribute that the function uses on
it (the whole class, for a field), itself or from a class above, and when each method that is called takes the arguments that it is given,
by the rule with which Python binds them (`bind` in `code_intel/review/signatures.py`, which the review asks, too). Nobody sees
what a `*` or a `**` holds, so there a method counts when anything in it would do.
The call leads to each such class.

**It is always possible (0.6), never certain.** A caller may pass something of its own. `callers` says why the link is there: "nothing
says what the value is; this class has all that is used on it: clear, total".

**None when a type of Python fits as well.** `match.group(1)` is `re.Match`'s, although a class of the project has a `group`. Python's
types are asked themselves, with their arguments: the builtins, `io` for `open()`, and those of each library module that a file of the
project imports. There is no list of names.

**None where the value is known otherwise, or can be anything else:** a written type, a name that the function binds again, `*args` and
`**kwargs`, what pytest hands to a test, and `base.run(self)`, where the value is a class and no object.
Where one call on the value has a link, by our own rules or by a type checker, the value is known, and nothing is guessed at the others.

**A class of the tests counts for the calls of the tests alone.**

**An update equals a full build.** Each file keeps its open calls; the classes are looked at anew in every build, since one that comes
later, in a file that nobody names here, can stand there too. So an update does not read the file of a caller again
for such a link.

## Alternatives

- **The most likely class alone.** With two that fit, one link would be wrong half of the time, and the answer would not say so.
- **To follow the value from the callers.** It gives certain links, and is built as a step of its own. It needs every caller to be in the
  project; a library's are not.
- **To say "a call that we could not link" in the answer.** The user would have to look for it himself. The question was who calls it.

## Consequences

More possible links in code without types, few in code that writes them. A method that is used only through
such a value lives when its class is used, as one that an override reaches does.

A review shows such a call to the reviewer as one that may be. No finding and no count stands on it: that `Cart.total` raises now breaks
nothing in `pay` when `pay` gets an `Invoice`.

## Evidence

Mac, one build each unless said.

| Project | Calls that lead somewhere now | CPU time of a build, median of three |
|---|---|---|
| Pygments | 13 | 4.8 s, now 5.0 s |
| botocore | 336 | 6.5 s, now 6.7 s |
| fsspec | 176 | |

- 60 calls of a first version were drawn and read in the source: at 59 the class that runs is among the links. The other was
  `base.run(self)`, which has no link now.
- In nine projects that write their types (requests, HTTPX, Jinja, Flask, Click, urllib3, Rich, FastAPI, pytest) 93 links in 78 calls
  came, all read; no other link changed. At four calls the object is one of another package (werkzeug's test client has `post`, as Flask's
  `Scaffold` has), so that what runs is not among them. That is why such a link is never certain.
- One call gets few: in botocore 255 of 336 lead to one class, the most to 13; in fsspec 115 of 177, the most to 18, the classes of one
  file system each. One method gets up to 47 such callers (`ReSTDocument.write` in botocore: 27 in
  `style.py` and 20 in eight other files of the program, where two tests were all that had a link). So `callers` names those who surely call first, and counts the others apart.
- In Pygments 461 calls have no link, as a type of Python fits: `match.start()`. Most of these are a `re.Match`.

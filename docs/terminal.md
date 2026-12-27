# Ask the graph from the terminal

The questions the MCP tools answer for an agent, as tables for a person: who calls this, what breaks if it changes,
where a name is defined, what is dead, and what a diff can break. The commands use the same traversal as the MCP tools,
so the terminal and an agent give the same answer for the same graph.

Build the graph once with `code-intel build`; after an edit in Go, Python, TypeScript or JavaScript the next question updates it by itself. Then ask:

| Command | Answers |
|---|---|
| `code-intel where format_price` | every definition of a name, with callers and dead/alive |
| `code-intel explain task boards` | how it works: the functions a topic runs through, in order, with their code |
| `code-intel callers Cart.add_item` | who calls it, and who only refers to it |
| `code-intel impact shop/cart.py:42 --depth 2` | dependents by tier, and the tests that reach the symbol |
| `code-intel dead shop/ --possibly` | confirmed and suspected dead code under a path |
| `code-intel diff-impact main...HEAD` | what this branch changes, and what to check before merging |

Every command takes `--json` (for scripts and agents), `--db` (default: the graph of `--repo`) and `--repo` (default: the
repository you stand in, from any folder of it). Each answers for the files as they are now, saved or committed: it compares
them with the graph and [updates it first](freshness.md#a-question-brings-the-graph-up-to-date) when Go, Python, TypeScript
or JavaScript differs. An edited file of another language counts from the next build on, and the answer names it.

## What the answers look like

Here is a five-file shop, committed once and built with `code-intel build`. The output below is real, not typed by
hand: a test builds these files, runs each command, and fails when what it prints differs from this page. The output
was printed at `COLUMNS=120`. Piped output is 160 columns wide unless `COLUMNS` says otherwise.

??? example "The shop's five files"

    ```python title="shop/__init__.py"
    """A tiny shop: a cart and its prices."""

    from shop.checkout import quick_buy

    __all__ = ["quick_buy"]
    ```

    ```python title="shop/pricing.py"
    def format_price(cents):
        return f"${cents / 100:.2f}"


    def bulk_discount(cents, quantity):
        return cents * quantity * 0.9
    ```

    ```python title="shop/cart.py"
    from shop.pricing import format_price


    class Cart:
        def __init__(self):
            self.items = []

        def add_item(self, name, cents):
            self.items.append((name, cents))

        def total(self):
            return sum(cents for _, cents in self.items)

        def receipt(self):
            return format_price(self.total())

        def __add__(self, other):
            both = Cart()
            both.items = self.items + other.items
            return both
    ```

    ```python title="shop/checkout.py"
    from shop.cart import Cart


    def quick_buy(name, cents):
        cart = Cart()
        cart.add_item(name, cents)
        return cart.receipt()
    ```

    ```python title="tests/test_cart.py"
    from shop.cart import Cart


    def test_receipt():
        cart = Cart()
        cart.add_item("tea", 350)
        assert cart.receipt() == "$3.50"
    ```

`where` lists every definition of a name, with its callers and whether it is alive:

```console
$ code-intel where format_price
1 definition(s) of 'format_price'
kind     ┃ name         ┃ where             ┃ callers ┃ status ┃ id
━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Function │ format_price │ shop/pricing.py:1 │ 1       │ alive  │ shop/pricing.py:format_price:Function
```

`callers` lists what calls a symbol, production code first; what only may call it (`conf` 0.60) stands below and is
counted apart, and code that only refers to it (imports it, passes it on, extends it) stands in a table of its own. `conf` is the edge's confidence (see [Tiers](#tiers)).
Then it says what a search of the files finds besides: each line of code that names the symbol and that no link explains, and how many lines are no use of it:

```console
$ code-intel callers Cart.add_item
Callers of Method shop.cart:Cart.add_item  shop/cart.py:8
2 callers
caller       ┃ kind     ┃ where                ┃ at ┃ via   ┃ conf
━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━╇━━━━╇━━━━━━━╇━━━━━
quick_buy    │ Function │ shop/checkout.py:4   │ 6  │ CALLS │ 0.80
test_receipt │ Function │ tests/test_cart.py:4 │ 6  │ CALLS │ 0.80

Every line in the project's files that names `add_item`, as they are now, is above or counted here: a text search finds
no more. A use under another name is not in the text.
```

Where a class builds one of its own (`Node(..)` in a method of `Node`, `cls(..)`, `new this.constructor(..)`, `Leaf{..}`,
`Self::new(..)`), a line above the tables says so. These places are no callers and in no number, but who changes how the class
is built has to change them, too. `--json` has the members and their places under `own_uses`, and `impact` the places in its line "Inside itself".
Here `Cart.__add__` builds the cart that it gives, in line 18:

```console
$ code-intel callers Cart
Callers of Class shop.cart:Cart  shop/cart.py:4
In the class itself: 1 line, 18
2 callers
caller       ┃ kind     ┃ where                ┃ at      ┃ via   ┃ conf
━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━╇━━━━━
quick_buy    │ Function │ shop/checkout.py:4   │ 5, 6, 7 │ CALLS │ 1.00
test_receipt │ Function │ tests/test_cart.py:4 │ 5, 6, 7 │ CALLS │ 1.00

2 refer to it in other ways
symbol       ┃ kind ┃ where              ┃ at ┃ via     ┃ conf
━━━━━━━━━━━━━╇━━━━━━╇━━━━━━━━━━━━━━━━━━━━╇━━━━╇━━━━━━━━━╇━━━━━
checkout.py  │ File │ shop/checkout.py   │ 1  │ IMPORTS │ 0.90
test_cart.py │ File │ tests/test_cart.py │ 1  │ IMPORTS │ 0.90

Every line in the project's files that names `Cart`, as they are now, is above or counted here: a text search finds no
more. A use under another name is not in the text.
```

`impact` follows dependents to the end: who calls a caller, and who calls that one. `--depth` stops it earlier. The
package's `__init__.py` imports `quick_buy`, so it is two hops away, at 0.80 × 0.9 for the import. The two callers
**use it directly**; the import is only **likely affected**. "Whole" stands there only when nobody can be missing. Else the answer
names what is left to read, by file and line: a line of code that no link explains, a line in settings or scripts, and a
line that hands the symbol on as a value:

```console
$ code-intel impact Cart.add_item
Impact of Method shop.cart:Cart.add_item  shop/cart.py:8
3 dependents: 2 use it directly  1 likely affected

USE IT DIRECTLY (2)
symbol       ┃ kind     ┃ where                ┃ at ┃ depth ┃ via   ┃ conf
━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━╇━━━━╇━━━━━━━╇━━━━━━━╇━━━━━
quick_buy    │ Function │ shop/checkout.py:4   │ 6  │ 1     │ CALLS │ 0.80
test_receipt │ Function │ tests/test_cart.py:4 │ 6  │ 1     │ CALLS │ 0.80

LIKELY AFFECTED (1)
symbol      ┃ kind ┃ where            ┃ at ┃ depth ┃ via     ┃ conf
━━━━━━━━━━━━╇━━━━━━╇━━━━━━━━━━━━━━━━━━╇━━━━╇━━━━━━━╇━━━━━━━━━╇━━━━━
__init__.py │ File │ shop/__init__.py │    │ 2     │ IMPORTS │ 0.72

1 line of code names one of these, and no link says what is meant there:
- `quick_buy`: shop/__init__.py: 5

Tests that reach it: tests/test_cart.py
Files most likely to change with it: shop/checkout.py, tests/test_cart.py, shop/__init__.py
```

`dead` says why it calls something dead. Nothing calls `bulk_discount`, nothing reads its name, and the package does
not export it. If `__init__.py` did not import and export `quick_buy`, it would be dead too, and `Cart` would be
reported as used only by a test:

```console
$ code-intel dead shop/ --possibly
Dead code under shop: 1 confirmed, 0 possibly dead

Confirmed dead (1)
symbol        ┃ kind     ┃ where             ┃ why
━━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
bulk_discount │ Function │ shop/pricing.py:5 │ 0 callers; 0 name reads outside its definition; not exported, not an
              │          │                   │ entry point; no registry / framework decorator
```

## Naming a symbol

Type a symbol the way you would say it:

| you type | it means |
|---|---|
| `add_item` | the definition named `add_item` |
| `Cart.add_item` or `shop.cart.Cart.add_item` | that method, by class or by full dotted path |
| `shop/cart.py:42` | the innermost function or class containing line 42 |
| `shop/cart.py` | the file |
| `shop/cart.py:Cart.add_item:Method` | a node id, used as is |

A name resolves when exactly one non-test definition has the highest kind (classes and functions before methods,
methods before constants). That is the rule the MCP tools use, so both pick the same symbol. Otherwise the command
lists the candidates and exits 2, and `--pick N` chooses one. It does not guess, because a wrong guess at a common
name such as `run` or `get` answers a different question with full confidence.

## Tiers

`impact` and `diff-impact` group dependents by whether they use the changed code directly, and by how sure the graph is
that a change reaches them. Each edge has a
confidence: how surely the build resolved its target (1.0 when certain, lower when the target was inferred), times a
weight for its type (calls, subclassing and implementations 1.0, imports 0.9, type uses 0.8, and 0.9 from a nested
def to the def that holds it, which returns or registers it). A dependent's
confidence is the product along its best path from what changed:

- **use it directly**: a direct use at 0.7 or more: a resolved call, a subclass, an implementation, an import, or code that
  builds the object when its `__init__` changed;
- **likely affected**: any other path at 0.3 or more: a caller of a caller, or an unsure direct call;
- **may need testing**: below 0.3, usually several weak hops away.

A caller of a caller does not break when a signature changes: the code it calls still has the same one. So a chain of
certain calls is **likely affected** from the second hop on, however certain it is. Within a tier, production
code comes before tests, and the surest first.

`impact` does not know what you are going to change, so it says of nobody that they break. `diff-impact` does know, and looks at
what became of each declaration. Who uses it directly is then in one of three tiers, with the reason beside it:

- **will break**: it uses a name that is gone, or one that it cannot see any more (`export`, `pub`, `private`); its call, read as it
  stands after the change, is refused now in Python, Go, TypeScript, Rust or Java (`it takes 2 arguments now, and this gives 1`); it
  builds a Python dataclass or named tuple as before, and a value goes to another field now; it calls what became a property, or sets
  one that has no setter now;
- **may not fit**: something else that it relies on is another now, or its call cannot be read (`price(*row)`, a function that is
  handed on), or only the types say which of several signatures it means: a type, the result, a decorator, a receiver, an `async`, a generator;
- **use it directly**: only the body changed, or the call fits as before. It may behave differently, and it does not break.

What a file does outside of every function, as a script or a test does, is told with the file. One that only imports what changed, or only hands
it on (`export default price`), is in no tier, unless that import breaks.

"Only the body" is found by exclusion: everything else in the declaration has to say what it said
([0171](decisions/0171-red-needs-a-reason-in-the-change.md)).
[Concepts](concepts.md) explains the edges and resolution tiers behind these.

## `diff-impact`: what a diff can break

`diff-impact` reads the diff line by line, from both sides: an added line counts in the symbol around it now, a removed
line in the symbol that was around it. The change is attributed to the innermost symbol: a method, not its class. A
one-line fix in a module with 40 functions reports one changed function, not 40, and deleting a function does not mark
the one above it. A Python, TypeScript or JavaScript symbol whose docstring, comments or layout alone changed is listed as
`text`: it still selects tests, but nothing that calls it is reported as breaking. On click 8.3.2...8.3.3 (32 files
changed), the touched files hold 659 symbols; the report lists 54 as changed, 4 of them as `text`.

It reports:

- the changed symbols (a symbol the diff adds is marked `added`);
- **changed fields**: when only a field of a class, struct, interface or enum changed, its name, who sets it and who reads it
  by the links of the graph (Python, TypeScript, JavaScript and Go), and the other places in the code that name it. Those are unproven: another class
  may have a field of that name. None of them is in a tier. Who uses the class
  is likely affected; who builds a Python dataclass or `NamedTuple` will break where its new constructor refuses the old call;
- **changed values** (a constant or a variable at the top of a file, in TypeScript and JavaScript an exported `const`) whose value or
  type is another now, who sets it and who reads it by the links of the graph (Python, TypeScript, JavaScript and Go), also through a
  constant that is made from it (`TIMEOUT = BASE * 2`). The tests that run who reads it are among the tests to run. Where the graph
  has nobody who reads it, the notes say so, and an `export let` has that note alone;
- every dependent by tier;
- **callers outside the diff**: code that depends on the change but that the diff does not touch, which is the part
  a reviewer has not seen, with every line that calls or uses what changed;
- **what still uses a definition the diff deletes**, in Python and in Go a constant or a variable, too: that code will break. The function around the
  use is in the tiers too
  (via `REMOVED`), and for a use outside of every function the file, or what is made with it: in TypeScript an exported constant, in Go a
  variable of the package. An import at the top of a file is there only where nothing else in that file is told for the same name.
  A use that another definition answers now, and one the code does not settle (`x.name` on an object of unknown class, a guarded
  import), are listed apart;
- **notes** on what of the diff the lists do not cover: a file that does not parse, code changed at module level;
- dead code the diff adds;
- hubs it touches (8+ callers), and whether any test reaches them;
- the tests to run.

| Command | Compares |
|---|---|
| `code-intel diff-impact` | the working tree against `HEAD` |
| `code-intel diff-impact main` | the working tree against `main` |
| `code-intel diff-impact main...HEAD` | this branch since it left `main`, as a pull request shows it |
| `code-intel diff-impact --json` | the working tree against `HEAD`, as JSON (the `tests` key lists the tests to run, `test_commands` how to run them) |

Check the diff's new side out: the graph follows the files that you have.

On the shop from [What the answers look like](#what-the-answers-look-like), give `format_price` a thousands
separator:

```diff title="shop/pricing.py"
 def format_price(cents):
-    return f"${cents / 100:.2f}"
+    return f"${cents / 100:,.2f}"
```

```console
$ code-intel diff-impact
Diff impact HEAD (working tree): 1 changed symbols in 1 files; 3 dependents (0 will break, 0 may not fit, 1 use it
directly, 2 likely, 0 may need testing); 1 callers outside the diff

Changed symbols (1)
symbol       ┃ kind     ┃ where             ┃ change   ┃ lines ┃ callers
━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━╇━━━━━━━━
format_price │ Function │ shop/pricing.py:1 │ modified │ 1     │ 1

Callers outside the diff (1): check these
caller       ┃ where           ┃ at ┃ tier            ┃ calls        ┃ via
━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━╇━━━━╇━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━
Cart.receipt │ shop/cart.py:14 │ 15 │ USE IT DIRECTLY │ format_price │ CALLS

LIKELY AFFECTED, indirect (2)
symbol       ┃ where                ┃ at ┃ depth ┃ reaches
━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━╇━━━━╇━━━━━━━╇━━━━━━━━━━━━━
quick_buy    │ shop/checkout.py:4   │    │ 2     │ format_price
test_receipt │ tests/test_cart.py:4 │    │ 2     │ format_price

Tests to run: tests/test_cart.py
  python -m pytest tests/test_cart.py
```

The hunk falls inside `format_price`, so it is the one changed symbol, not every function in `shop/pricing.py`.
`Cart.receipt` calls it from outside the diff, in line 15. `quick_buy` and the test reach it through `receipt`, two hops away,
and `tests/test_cart.py` is the test to run.
[Pull requests](pull-requests.md) covers the same report posted on GitHub and checked before a push.

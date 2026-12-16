"""`code-intel sites` beyond Python: the same classes, on TypeScript, Go, Java and Rust repos built by `code-intel build`.

Each repo has the same shape: a target method `total` (`Total` in Go) on Cart, a method of the same name on Order, a
function that calls both on typed receivers, a comment and a string that name it. TypeScript is built as the
`--frontend` repository, which the graph stores under `frontend/`; `sites` must still answer on the real paths.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli

REPOS: dict[str, dict[str, str]] = {
    "typescript": {
        "src/cart.ts": """export class Cart {
  items: number[] = [];
  total(): number {
    return this.items.reduce((a, b) => a + b, 0);
  }
}

export class Order {
  total(): number {
    return 0;
  }
}

// the total decides the charge
export function checkout(cart: Cart, order: Order): number {
  const a = cart.total();
  const b = order.total();
  const label = `sum ${cart.total()}`;
  return a + b + label.length;
}

export const KEY = "total";
""",
        "src/api.ts": """import { Cart } from "./cart";

export function handle(): number {
  const c = new Cart();
  return c.total();
}
""",
    },
    "go": {
        "go.mod": "module example.com/shop\n\ngo 1.21\n",
        "shop/cart.go": """package shop

type Cart struct{ Items []int }

// Total sums the items.
func (c *Cart) Total() int {
	sum := 0
	for _, i := range c.Items {
		sum += i
	}
	return sum
}

type Order struct{}

func (o *Order) Total() int { return 0 }

func Checkout(c *Cart, o *Order) int {
	a := c.Total()
	b := o.Total()
	return a + b
}

var key = "Total"
""",
    },
    "java": {
        "src/main/java/shop/Cart.java": """package shop;

public class Cart {
    private int[] items = new int[0];

    public int total() {
        int sum = 0;
        for (int i : items) sum += i;
        return sum;
    }
}
""",
        "src/main/java/shop/Order.java": """package shop;

public class Order {
    public int total() { return 0; }
}
""",
        "src/main/java/shop/Checkout.java": """package shop;

public class Checkout {
    // the total decides the charge
    public static int checkout(Cart cart, Order order) {
        int a = cart.total();
        int b = order.total();
        return a + b;
    }

    static final String KEY = "total";
}
""",
    },
    "rust": {
        "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": """pub struct Cart {
    pub items: Vec<i32>,
}

impl Cart {
    pub fn total(&self) -> i32 {
        self.items.iter().sum()
    }
}

pub struct Order;

impl Order {
    pub fn total(&self) -> i32 { 0 }
}

// the total decides the charge
pub fn checkout<'a>(cart: &'a Cart, order: &Order) -> i32 {
    let a = cart.total();
    let b = order.total();
    a + b
}

pub const KEY: &str = "total";
""",
    },
}

#: Per language: the target, then (file, a needle naming the line, the class that line must get).
EXPECTED: dict[str, tuple[str, list[tuple[str, str, str]]]] = {
    "typescript": (
        "Cart.total",
        [
            ("src/cart.ts", "const a = cart.total()", "calls-target"),
            ("src/cart.ts", "${cart.total()}", "calls-target"),  # a later call on the same receiver as the edge
            ("src/api.ts", "return c.total()", "calls-target"),
            ("src/cart.ts", "const b = order.total()", "calls-other"),
            ("src/cart.ts", "// the total", "text"),
            ("src/cart.ts", 'KEY = "total"', "name-string"),
            ("src/cart.ts", "  total(): number {", "definition"),
        ],
    ),
    "go": (
        "Cart.Total",
        [
            ("shop/cart.go", "a := c.Total()", "calls-target"),
            ("shop/cart.go", "b := o.Total()", "calls-other"),
            ("shop/cart.go", "// Total sums", "text"),
            ("shop/cart.go", 'key = "Total"', "name-string"),
            ("shop/cart.go", "func (c *Cart) Total()", "definition"),
            ("shop/cart.go", "func (o *Order) Total()", "definition"),
        ],
    ),
    "java": (
        "Cart.total",
        [
            ("src/main/java/shop/Checkout.java", "int a = cart.total()", "calls-target"),
            ("src/main/java/shop/Checkout.java", "int b = order.total()", "calls-other"),
            ("src/main/java/shop/Checkout.java", "// the total", "text"),
            ("src/main/java/shop/Checkout.java", 'KEY = "total"', "name-string"),
            ("src/main/java/shop/Cart.java", "public int total()", "definition"),  # no keyword: the graph's def line
            ("src/main/java/shop/Order.java", "public int total()", "definition"),
        ],
    ),
    "rust": (
        "Cart.total",
        [
            ("src/lib.rs", "let a = cart.total()", "calls-target"),
            ("src/lib.rs", "let b = order.total()", "calls-other"),
            ("src/lib.rs", "// the total", "text"),
            ("src/lib.rs", 'KEY: &str = "total"', "name-string"),
            ("src/lib.rs", "pub fn total(&self) -> i32 {\n", "definition"),
        ],
    ),
}
CALLERS = {
    "typescript": ["src/api.ts:handle", "src/cart.ts:checkout"],
    "go": ["shop/cart.go:Checkout"],
    "java": ["src/main/java/shop/Checkout.java:Checkout.checkout"],
    "rust": ["src/lib.rs:checkout"],
}


def committed_repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run([*git, "add", "-A"], cwd=root, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=root, check=True)
    return root


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[Path, Path]]:
    """Each language's repo and its graph (outside the repo, so the graph's own files are never searched)."""
    out: dict[str, tuple[Path, Path]] = {}
    for lang, files in REPOS.items():
        base = tmp_path_factory.mktemp(lang)
        repo, db = committed_repo(base / "shop", files), base / "graph" / "graph.db"
        frontend = ["--frontend", str(repo)] if lang == "typescript" else []
        run = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), *frontend])
        assert run.exit_code == 0, run.output
        out[lang] = repo, db
    return out


def sites_json(built: dict[str, tuple[Path, Path]], lang: str) -> dict:
    import json

    repo, db = built[lang]
    run = CliRunner().invoke(cli, ["sites", EXPECTED[lang][0], "--db", str(db), "--repo", str(repo), "--tests", "--json"])
    assert run.exit_code == 0, run.output
    return json.loads(run.output)


def line_of(lang: str, path: str, needle: str) -> int:
    text = REPOS[lang][path]
    return text[: text.index(needle)].count("\n") + 1


@pytest.mark.parametrize("lang", list(REPOS))
def test_each_use_gets_the_class_its_line_calls_for(built: dict[str, tuple[Path, Path]], lang: str) -> None:
    hits = sites_json(built, lang)["hits"]
    got = {(h["path"], h["line"]): h["cls"] for h in hits}
    for path, needle, cls in EXPECTED[lang][1]:
        assert got.get((path, line_of(lang, path, needle))) == cls, (path, needle)


@pytest.mark.parametrize("lang", list(REPOS))
def test_the_confirmed_callers_are_named_by_the_files_an_agent_can_open(built: dict[str, tuple[Path, Path]], lang: str) -> None:
    assert sorted(sites_json(built, lang)["callers"]) == CALLERS[lang]


@pytest.mark.parametrize("lang", list(REPOS))
def test_only_the_string_that_names_it_is_left_open(built: dict[str, tuple[Path, Path]], lang: str) -> None:
    data = sites_json(built, lang)
    assert data["counts"]["unresolved-call"] == data["counts"]["reference"] == data["counts"]["graph-only"] == 0
    assert data["counts"]["name-string"] == 1

#!/usr/bin/env bash
# Local simulation of the pull-request report: no GitHub, no fork, no token.
# Makes a throwaway repo with a `main` and a `feature` branch, builds the graph at the head, writes the
# pull_request event GitHub would send, and runs `code-intel pr` as the Action does (a dry run: it prints the
# sticky comment instead of posting it). Then `code-intel prepush`, the same report as a pre-push check.
#
#   bash examples/pr-report-demo.sh [workdir]
set -euo pipefail

work="${1:-$(mktemp -d)}"
repo="$work/shop"
rm -rf "$repo" && mkdir -p "$repo/shop" "$repo/tests"
cd "$repo"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=demo GIT_AUTHOR_EMAIL=demo@example.com GIT_COMMITTER_NAME=demo GIT_COMMITTER_EMAIL=demo@example.com

touch shop/__init__.py tests/__init__.py
cat > shop/cart.py <<'PY'
def price_of(product):
    return product["price"]


def cart_total(items):
    return sum(price_of(p) * q for p, q in items)


def apply_coupon(total, code):
    return total - 5 if code == "SAVE5" else total
PY
cat > shop/checkout.py <<'PY'
from shop.cart import apply_coupon, cart_total


def checkout(items, code=None):
    return {"total": apply_coupon(cart_total(items), code)}
PY
cat > shop/orders.py <<'PY'
from shop.cart import cart_total


def order_summary(order):
    return f"{len(order['items'])} items, {cart_total(order['items'])}"
PY
cat > tests/test_checkout.py <<'PY'
from shop.checkout import checkout


def test_checkout_empty():
    assert checkout([]) == {"total": 0}
PY
git init -q --template= -b main && git add -A && git commit -q -m "shop: cart, checkout, orders"

# The pull request: discounted prices, a coupon helper removed (checkout still uses it), a helper nobody calls.
git checkout -q -b feature
cat > shop/cart.py <<'PY'
def price_of(product):
    return round(product["price"] * (1 - product.get("discount", 0)), 2)


def cart_total(items):
    return sum(price_of(p) * q for p, q in items)


def bulk_discount(items):
    return 0.1 if len(items) > 10 else 0
PY
git commit -q -am "cart: discounts; drop apply_coupon"

code-intel build --repo . --db .code-intel/graph.db >/dev/null
cat > "$work/event.json" <<JSON
{"number": 42, "pull_request": {"number": 42,
  "base": {"sha": "$(git rev-parse main)", "ref": "main"},
  "head": {"sha": "$(git rev-parse HEAD)", "ref": "feature", "repo": {"full_name": "demo/shop"}}},
 "repository": {"full_name": "demo/shop"}}
JSON

echo "== code-intel pr --event event.json   (what the Action would post on PR #42)"
GITHUB_EVENT_PATH="$work/event.json" code-intel pr --db .code-intel/graph.db --note "local simulation" || true
echo
echo "== code-intel prepush --fail-on removed-referenced   (the same report, before you push)"
code-intel prepush --db .code-intel/graph.db --fail-on removed-referenced || echo "(exit $?: the pre-push gate caught it)"

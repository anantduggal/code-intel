// Run with `npm test` (node --test; Node strips the TypeScript types).
import { test } from "node:test";
import assert from "node:assert/strict";
import { arcs, folded, heights, shown } from "./lines.ts";
import { HOME, address, answered, around, into, placeOf, within } from "./place.ts";
import type { Drawing, LookedAt, Mark, Row } from "./types";
import { hangsOn, madeOf, marked, markedBy, tested, whyEmpty } from "./words.ts";

const row = (label: string, more: Partial<Row> = {}): Row => ({ label, sub: "", open: {}, size: 1, code: [], hits: 0, names: [], end: false, ...more });
const drawn = (more: Partial<Drawing>): Drawing => ({ project: "shop", commit: "", built: "", level: "folder", top: "", rows: [], links: [], red: [], mark: null, looked_at: null, ...more });

test("an address holds the whole place, and comes back to it", () => {
  const places = [
    HOME,
    { ...HOME, scope: { in: "a b/c&d/" }, question: { dead: "" as const } },
    { ...HOME, scope: { in: "x/*", skip: "300", kind: "class" as const, calls: "1" as const }, names: 1 },
    { ...HOME, question: { dead: "" as const }, names: 3 },
    { ...HOME, scope: { at: "pkg/a.py:run:Function" }, question: { break: "pkg/b.py:Store.save:Method" } },
    { ...HOME, scope: { by: "group" as const, tests: "1" as const }, question: { changes: "a&b=c+d #e" } },
    { ...HOME, path: { from: "main", to: "", all: false } },
    { ...HOME, path: { from: "main", to: "pkg/a.py:run:Function", all: true } },
  ];
  for (const p of places) assert.deepEqual(placeOf(address(p)), p, address(p));
});

test("the addresses that `explore` prints and that people have kept lead to the same thing", () => {
  assert.deepEqual(placeOf("#/?changes=origin/main...HEAD").question, { changes: "origin/main...HEAD" });
  assert.deepEqual(placeOf("#/?changes=").question, { changes: "" });
  assert.deepEqual(placeOf("#/?changes=a%26b%3Dc%2Bd%20%23e").question, { changes: "a&b=c+d #e" });
  assert.deepEqual(placeOf("#/?dead").question, { dead: "" });
  assert.deepEqual(placeOf("#/?path=BaseCommand.main&to=pkg/a.py:run:Function&edges=all").path, { from: "BaseCommand.main", to: "pkg/a.py:run:Function", all: true });
  assert.deepEqual(placeOf("#/community/community%3A7%3ACommunity?dead"), { ...HOME, scope: { group: "community:7:Community" }, question: { dead: "" } });
  assert.equal(placeOf("#/community/community%3A7%3ACommunity?node=a.py%3Arun%3AFunction").scope.at, "a.py:run:Function");
  assert.deepEqual(placeOf(""), HOME);
});

test("the way back leads through every folder, and a question comes along", () => {
  const p = { ...HOME, scope: { in: "src/shop/cart.py", kind: "class" as const }, question: { dead: "" as const } };
  const inGroup = around({ ...HOME, scope: { group: "g1", in: "src/a.py" } }, "app", "Payment");
  assert.deepEqual(inGroup.map((s) => s.name), ["app", "groups", "Payment", "src", "a.py"]);
  assert.deepEqual(inGroup.slice(2, 4).map((s) => address(s.place)), ["#/?group=g1", "#/?in=src/&group=g1"]);
  const steps = around(p, "app");
  assert.deepEqual(steps.map((s) => s.name), ["app", "src", "shop", "cart.py"]);
  assert.equal(address(steps[2].place), "#/?in=src/shop/&kind=class&dead");
  assert.deepEqual(around({ ...HOME, scope: { at: "src/a.py:run:Function" } }, "app").map((s) => s.name), ["app", "src", "a.py"]);
  assert.equal(address(within(p, { at: "x" })), "#/?at=x&kind=class&dead");
  assert.equal(address(into(p, { in: "b.py" })), "#/?in=b.py&dead"); // nothing says that this file has a class
  const last = (path: string) => around({ ...HOME, scope: { in: path } }, "app").map((s) => s.name);
  assert.deepEqual([last("src/*"), last("*"), last("src/.")], [["app", "src", "small folders"], ["app", "small folders"], ["app", "src", "files in it"]]);
});

test("a page that chose its function hands it on, and only where nobody asked something", () => {
  const d = drawn({ mark: { kind: "break", subject: { id: "f", name: "f", short: "f", file: "", line: 1 } } as Drawing["mark"] });
  assert.equal(address(within(answered(HOME, d), { in: "src/" })), "#/?in=src/&break=f");
  assert.deepEqual(answered({ ...HOME, question: { dead: "" } }, d).question, { dead: "" });
  assert.deepEqual(answered(HOME, drawn({})).question, {});
  const old = { ...HOME, scope: { in: "src/", group: "gone" }, question: { break: "gone" } };
  assert.equal(address(answered(old, { ...d, scope: { in: "src/" } })), "#/?in=src/&break=f"); // what is gone is in no link of the page
  assert.deepEqual(answered({ ...HOME, scope: { at: "f" }, question: { changes: "" } }, d).question, { changes: "" });
});

const subject = { id: "p", name: "Shop.price", short: "price", file: "shop.py", line: 1 };
const breaks: Mark = { kind: "break", subject, count: 1, direct: 1, elsewhere: 0, perhaps_elsewhere: 0, in_tests: 0, test_files: 0, test_files_perhaps: 0, certain: 0, perhaps: 0, start: 0, listed: 1, names: [{ id: "t", name: "total", short: "total", why: "", file: "", line: 5, test: false, kind: "Function", rank: 1, sure: true, open: { at: "t" } }] };

test("the two black sentences say what it is made of and what hangs on what", () => {
  const two = drawn({ level: "function", files: 1, kinds: { function: 2 }, rows: [row("total"), row("price")], links: [[0, 1, 1]] });
  assert.deepEqual([madeOf(two), hangsOn(two)], ["1 file, 2 functions.", "total uses price."]);
  const three = { ...two, rows: [row("pay"), row("total"), row("price")] };
  assert.equal(hangsOn({ ...three, links: [[0, 1, 1], [0, 2, 1]] }), "pay uses 2 of them.");
  assert.equal(hangsOn({ ...three, links: [[0, 2, 1], [1, 2, 1]] }), "2 of them use price.");
  const many = drawn({ kinds: { function: 8000, class: 993 }, rows: [row("a"), row("b")], parts: 17, base: { name: "a/graph.py", by: 13 }, links: [[0, 1, 1]] });
  assert.deepEqual([madeOf(many), hangsOn(many)], ["17 parts, 8,993 functions and classes.", "13 of them use a/graph.py."]);
  const cut = { ...three, rows: [row("pay"), row("price"), { ...row("275 more"), rest: true }] };
  assert.equal(hangsOn({ ...cut, links: [[0, 1, 1], [0, 2, 9], [1, 2, 9]] }), "pay uses price."); // not "2 of them use 275 more"
  assert.equal(madeOf({ ...two, kinds: {}, files: 0, rows: [] }, "type"), "No type here.");
});

test("the red one says what can break, apart from it what only may, and never that nothing can", () => {
  const said = (m: Partial<Mark>) => { const d = drawn({ mark: { ...breaks, ...m } }); return [marked(d), markedBy(d)]; };
  assert.deepEqual(said({}), ["Change price: total can break.", "directly."]);
  assert.deepEqual(said({ count: 664, direct: 108, perhaps: 2 }), ["Change price: 664 of them can break.", "108 directly, the others through them; 2 more may, the way to them is not sure."]);
  assert.deepEqual(said({ count: 0, perhaps: 2 }), ["Change price: 2 of them may break.", "The way to them is not sure."]);
  assert.deepEqual(said({ count: 0, elsewhere: 664 }), ["Change price: 664 can break, none of them here.", ""]);
  assert.deepEqual(said({ count: 0, perhaps_elsewhere: 3, in_tests: 1 }), ["Change price: 3 may break, none of them here.", "The way to them is not sure."]);
  assert.deepEqual(said({ count: 0, note: "Risk unknown, not zero." }), ["Change price: no user of it was found.", "Risk unknown, not zero."]);
  assert.equal(said({ count: 0, in_tests: 2 })[0], "Change price: only tests are known to use it.");
  // Whoever comes by a route is no user in the graph. The folder of its handler says so as well as its own page
  assert.equal(said({ count: 0, entry: "route", entries: 1 })[0], "Change price: who comes by its route can break.");
  assert.equal(said({ count: 0, entry: "route", entries: 0 })[0], "Change price: who comes by it can break.");
  assert.equal(tested({ ...breaks, test_files: 3, test_files_perhaps: 1 }), "3 test files reach it, 1 more may.");
});

test("dead code keeps the three grades of the command apart", () => {
  const said = (m: Partial<Mark>) => { const d = drawn({ mark: { ...breaks, kind: "dead", ...m } }); return [marked(d), markedBy(d)]; };
  assert.deepEqual(said({ count: 62, certain: 55, direct: 7, perhaps: 53 }), ["Nothing uses 55 things here.", "Only dead code uses 7 more. 53 more are perhaps unused."]);
  assert.deepEqual(said({ count: 7, direct: 7, perhaps: 53 }), ["Only dead code uses 7 things here.", "53 more are perhaps unused."]);
  assert.deepEqual(said({ count: 0, direct: 0, perhaps: 1 }), ["Nothing is surely unused here.", "1 is perhaps unused."]);
});

test("a diff is told in the words of the tool, also what it removes", () => {
  const gone = (key: string) => ({ name: "total", file_path: "a.py", old_line: 1, referenced_by: [], rebound: [], unclear: [], [key]: [{ file_path: "b.py", lines: [3] }] });
  const said = (m: Partial<Mark>) => { const d = drawn({ mark: { ...breaks, kind: "changes", changed_total: 0, count: 0, files: ["a.py"], ...m } }); return [marked(d), markedBy(d), tested(d.mark!)]; };
  const none = "No changed function, method or class in the graph.";
  assert.deepEqual(said({}), [none, "1 file in the diff.", ""]);
  assert.deepEqual(said({ changed_total: 1, count: 7, elsewhere: 4, other_files: 2, perhaps: 3, test_files: 1 }), ["1 change: 7 here changed or can break.", "1 file in the diff, and 2 without code; 3 more may, the way to them is not sure.", "1 test file reaches it."]);
  assert.equal(said({ changed_total: 1, elsewhere: 4 })[0], "1 change, none of them here.");
  assert.deepEqual([said({ perhaps_elsewhere: 4 })[0], said({ perhaps: 3, perhaps_elsewhere: 1 })[0]], ["4 may break, none of them here.", "3 here may break."]);
  assert.deepEqual(said({ removed: [gone("unclear"), gone("unclear")] }), [none, "1 file in the diff. Unclear uses of removed names: 2.", ""]);
  assert.deepEqual(said({ removed: [gone("referenced_by")], count: 2 }).slice(0, 2), ["2 can break.", "1 file in the diff. Removed, but still used: 1."]);
});

test("a graph without a definition says why, whatever the cause", () => {
  const at: LookedAt = { files: 3, read: 0, skipped: 0, endings: [[".md", 2], [".txt", 1]], constants: 0, ignored: [], languages: ["Go", "Python"], languages_off: [], left_out: 0 };
  assert.deepEqual(whyEmpty(at), ["The build looked at 3 files (2 .md, 1 .txt). None is in a language that it knows.", "code-intel reads Go, Python."]);
  assert.deepEqual(whyEmpty({ ...at, read: 1, constants: 2 }), ["The build read 1 file of code. No function and no class is defined there, only 2 constants."]);
  assert.equal(whyEmpty({ ...at, ignored: ["a.py", "b.py", "c.py", "d.py", "src/"] }).at(-1), "Not read, because git ignores it: a.py, b.py, c.py and 2 more.");
  assert.deepEqual(whyEmpty({ ...at, skipped: 3, languages_off: ["Python"] }), ["The build read no code: a setting kept 3 files from it.", "Switched off for this build: Python."]);
  assert.deepEqual(whyEmpty({ ...at, files: 0, left_out: 5 }), ["The build found no file to read.", "Left out by the project's own settings: 5 files."]);
});

test("of one definition with many users the first stand there, one row holds the others, and nothing gets lost", () => {
  const rows = [...Array.from({ length: 86 }, (_, i) => row(`user ${i}`, { hits: i === 5 ? 0 : 1 })), row("it", { end: true }), row("used")];
  const one = { id: "", name: "it", kind: "Function", file: "", line: 1, end: 2, doc: "", dead: null, reason: "", users: 86, perhaps: 0, tests: 0, holds: [], uses: 1, group: null };
  const d = drawn({ level: "one", rows, one });
  const few = folded(d, false);
  assert.deepEqual(few.rows.map((r) => r.label).slice(6), ["user 6", "79 more use it", "it", "used"]);
  assert.deepEqual(few.links.filter(([a]) => a === 7), [[7, 8, 1]]);
  assert.deepEqual(few.red.map(([user]) => user), [0, 1, 2, 3, 4, 6, 7]); // the sixth only may use it
  assert.equal(folded(d, true).rows.length, 88);
  // A route stands above its handler and is no user: the lines still meet at the handler, and nothing that it uses is lost.
  const routed = drawn({ level: "one", rows: [row("GET /cart"), row("user", { hits: 1 }), row("it", { end: true }), row("load"), row("save")], one: { ...one, users: 1, uses: 2 } });
  const seen = folded(routed, false);
  assert.deepEqual([seen.rows.map((r) => r.label), seen.links, seen.red], [["GET /cart", "user", "it", "load", "save"], [[0, 2, 1], [1, 2, 1], [2, 3, 1], [2, 4, 1]], [[1, 2, 1]]]);
  assert.equal(hangsOn({ ...d, one: { ...one, perhaps: 6 } }), "80 use it, 6 more may. It uses 1.");
  assert.equal(hangsOn({ ...d, one: { ...one, users: 0, tests: 5, uses: 0 } }), "Only tests are known to use it, 5 of them.");
  assert.equal(hangsOn({ ...d, one: { ...one, users: 0, uses: 0 } }), "No user of it was found.");
  assert.equal(hangsOn({ ...d, one: { ...one, users: 0, uses: 2 }, mark: { ...breaks, count: 0, entry: "route", entries: 1 } }), "A route leads to it. It uses 2.");
  assert.equal(folded({ ...d, rows: rows.slice(80), one: { ...one, users: 6 } }, false).rows.length, 8);
});

test("every line stays in its column, those that lead back up on the left", () => {
  const high = heights(Array.from({ length: 17 }, () => row("x")), "folder", 590, 20);
  assert.ok(high.reduce((a, b) => a + b, 0) <= 590 && high.every((h) => h >= 32));
  const { grey, axis, width } = arcs([[0, 16, 5], [3, 4, 1], [16, 2, 2]], [], high, 300);
  for (const { d } of grey) {
    const [x, reach] = [Number(d.match(/^M([\d.]+)/)![1]), Number(d.match(/A([\d.]+)/)![1])];
    assert.ok(x > axis ? x + reach <= width : x - reach >= 0, d);
  }
});

test("the word that breaks is always in sight, however long its line is", () => {
  const line = "nodes_delete = tuple(sorted(i for i in before.nodes if graph.get_node(i) is None))";
  const { text, at } = shown(line, "get_node", true);
  assert.equal(text.slice(at, at + 8), "get_node");
  assert.ok(at + 8 < 30 && text.startsWith("\u2026"));
  assert.deepEqual(shown("x = get_node(1)", "get_node", true), { text: "x = get_node(1)", at: 4 });
  assert.equal(shown(line, "get_node", false).text, line);
  assert.equal(shown("$emit(a)", "$emit", true).at, 0);
});

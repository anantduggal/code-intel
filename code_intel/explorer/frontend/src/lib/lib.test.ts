// Run with `npm test` (node --test; Node strips the TypeScript types).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { decodeHash, encodeHash, nameFromId, overlayKey } from "./hash.ts";
import { computeLayout, extendLayout, fibonacciShell, targetRadius } from "./layout.ts";
import { deadByStar } from "./dead.ts";
import { whyEmpty } from "./empty.ts";
import { lightenTowardWhite, regionsFor, stellarColor } from "./colors.ts";
import { cypherForIds, cypherString, ID_CHUNK } from "../api/rpc.ts";
import { firstShown, pathEdgeKeys, pathHops, pathTint, pickPath } from "./path.ts";
import { formatPlaces, linesOf } from "./utils.ts";
import { PATH_COLORS } from "./colors.ts";
import type { DeadSymbol, GraphData, GraphNode, Place, TracePath, TraceResult, TraceStep } from "./types";

test("hash routing round-trips galaxy, community and selected node", () => {
  assert.deepEqual(decodeHash(""), { view: { kind: "galaxy" }, nodeId: null, overlay: null });
  assert.deepEqual(decodeHash("#/"), { view: { kind: "galaxy" }, nodeId: null, overlay: null });
  const view = { kind: "community" as const, communityId: "community:7:Community" };
  const node = "pkg/a.py:run:Function";
  const h = encodeHash(view, node);
  assert.deepEqual(decodeHash(h), { view, nodeId: node, overlay: null });
  assert.equal(encodeHash({ kind: "galaxy" }), "#/");
});

test("an overlay rides in the URL: each kind round-trips, and a link reads as typed", () => {
  const galaxy = { kind: "galaxy" as const };
  const run = { id: "pkg/a.py:run:Function", name: "run" };
  const save = { id: "pkg/b.py:Store.save:Method", name: "Store.save" };
  const overlays = [
    { kind: "dead" as const },
    { kind: "changes" as const, ref: "origin/main...HEAD" },
    { kind: "changes" as const, ref: "" },
    { kind: "changes" as const, ref: "a&b=c+d #e" },
    { kind: "path" as const, source: run, target: null, allEdges: false },
    { kind: "path" as const, source: run, target: save, allEdges: true },
  ];
  for (const overlay of overlays) {
    const h = encodeHash(galaxy, "pkg/c.py:x:Function", overlay);
    assert.deepEqual(decodeHash(h).overlay, overlay, h);
    assert.equal(decodeHash(h).nodeId, "pkg/c.py:x:Function");
  }
  // What a person (or `pr` / `review`) would write by hand.
  assert.equal(encodeHash(galaxy, null, { kind: "changes", ref: "origin/main...HEAD" }), "#/?changes=origin/main...HEAD");
  assert.equal(encodeHash(galaxy, null, { kind: "dead" }), "#/?dead");
  assert.deepEqual(decodeHash("#/?changes=HEAD~3").overlay, { kind: "changes", ref: "HEAD~3" });
  assert.deepEqual(decodeHash("#/?path=main&to=style").overlay, {
    kind: "path",
    source: { id: "main", name: "main" },
    target: { id: "style", name: "style" },
    allEdges: false,
  });
  // The key is what tells the page's own report from a new URL.
  assert.equal(overlayKey(null), "");
  assert.notEqual(overlayKey({ kind: "changes", ref: "" }), overlayKey(null));
  assert.equal(nameFromId("pkg/b.py:Store.save:Method"), "Store.save");
});

test("an id list comes back whole: the bridge's default LIMIT (100 rows) does not cut it", async () => {
  const sent: string[] = [];
  const realFetch = globalThis.fetch;
  // The bridge as the page sees it: every listed id matches one row; LIMIT 100 unless the query names one; SKIP kept.
  globalThis.fetch = (async (_url: unknown, init?: { body?: unknown }) => {
    const query: string = JSON.parse(String(init?.body)).params.arguments.query;
    sent.push(query);
    const ids = [...query.matchAll(/'([^']*)'/g)].map((m) => m[1]);
    const limit = Number(/LIMIT (\d+)/.exec(query)?.[1] ?? 100);
    const skip = Number(/SKIP (\d+)/.exec(query)?.[1] ?? 0);
    const text = JSON.stringify(ids.slice(skip, skip + limit).map((id) => ({ id })));
    return new Response(JSON.stringify({ jsonrpc: "2.0", id: 1, result: { content: [{ type: "text", text }] } }));
  }) as typeof fetch;
  try {
    const ids = Array.from({ length: 450 }, (_, i) => `pkg/m.py:f${i}:Function`);
    const rows = await cypherForIds<{ id: string }>(ids, (list) => `MATCH (n:CodeNode) WHERE n.id IN ${list} RETURN n.id AS id ORDER BY id`);
    assert.deepEqual(rows.map((r) => r.id), ids);
    assert.equal(sent.length, Math.ceil(ids.length / ID_CHUNK), "one request per chunk");
  } finally {
    globalThis.fetch = realFetch;
  }
});

function node(id: string): GraphNode {
  return { id, x: 0, y: 0, z: 0, label: "Function", name: id, size: 1, color: "#fff" };
}

test("layout is deterministic and spreads nodes", () => {
  const data: GraphData = {
    nodes: ["a", "b", "c", "d", "e"].map(node),
    edges: [{ source: "a", target: "b", type: "CALLS" }, { source: "b", target: "c", type: "CALLS" }],
    total_nodes: 5,
  };
  const one = computeLayout(data), two = computeLayout(data);
  assert.deepEqual(one.nodes.map((n) => [n.x, n.y, n.z]), two.nodes.map((n) => [n.x, n.y, n.z]));
  const distinct = new Set(one.nodes.map((n) => `${n.x.toFixed(2)},${n.y.toFixed(2)},${n.z.toFixed(2)}`));
  assert.equal(distinct.size, 5);
});

test("extendLayout leaves placed nodes where they are", () => {
  const placed = computeLayout({ nodes: ["a", "b", "c"].map(node), edges: [], total_nodes: 3 }).nodes;
  const added = extendLayout(placed, [node("d")], [{ source: "a", target: "d", type: "CALLS" }]);
  assert.equal(added.length, 1);
  assert.ok(Number.isFinite(added[0].x));
  const a = placed[0];
  assert.ok(Math.hypot(added[0].x - a.x, added[0].y - a.y, added[0].z - a.z) < 80, "new node lands near its neighbour");
});

test("fibonacci shell returns points at the radius", () => {
  const pts = fibonacciShell([10, 0, 0], 5, 20);
  assert.equal(pts.length, 20);
  for (const [x, y, z] of pts) assert.ok(Math.abs(Math.hypot(x - 10, y, z) - 5) < 1e-9);
});

test("colours and regions", () => {
  assert.equal(stellarColor(0), "#ff5f3a");
  assert.equal(stellarColor(100), "#a9c4ff");
  assert.equal(lightenTowardWhite("#000000", 1), "#ffffff");
  assert.deepEqual(regionsFor([["django/db/models"], ["django/contrib/admin"], ["tests/x"]]), ["django/db", "django/contrib", "tests"]);
});

test("cypherString builds quote-safe literals", () => {
  assert.equal(cypherString("plain"), "'plain'");
  assert.equal(cypherString("a\\b"), "'a\\\\b'");
  assert.equal(cypherString("it's"), `'it' + "'" + 's'`);
});

function step(id: string, via: string | null = "CALLS"): TraceStep {
  return { id, name: id, kind: "Function", file: "a.py", line: 1, end_line: 2, is_test: false, via, called_at: [], edge_confidence: 1 };
}

// The same examples as test_the_places_are_written_as_the_page_writes_them (code_intel/tests/test_every_call_place.py) reads.
test("places are written as the text answers write them", () => {
  const examples = JSON.parse(readFileSync(new URL("./places.examples.json", import.meta.url), "utf8")) as { places: Place[]; said: string }[];
  for (const { places, said } of examples) assert.equal(formatPlaces(places), said);
  assert.deepEqual([linesOf([[5, 12]]), linesOf([[13, 11], [13, 25]]), linesOf([[5], [8]])], ["line 5", "line 13 (2 times)", "lines 5, 8"]);
  assert.equal(linesOf([]) + linesOf(undefined), "");
});

test("path overlay: hops follow the tool's edges, tints mark start / end / between and the stars crossed", () => {
  const path: TracePath = { hops: 3, confidence: 0.54, steps: [step("a", null), step("b"), step("C", "constructs"), step("d")] };
  assert.deepEqual(pathHops(path), [
    { source: "a", target: "b", type: "CALLS" },
    { source: "b", target: "C", type: "constructs" },
    { source: "C", target: "d", type: "CALLS" },
  ]);
  assert.deepEqual([...pathEdgeKeys(path)], ["a|b", "b|C", "C|d"]);

  const flat = pathTint(path, null);
  assert.deepEqual([flat.get("a"), flat.get("b"), flat.get("C"), flat.get("d")], [PATH_COLORS.source, PATH_COLORS.hop, PATH_COLORS.hop, PATH_COLORS.target]);
  // Galaxy: a, b in community x; C in y; d in x too. x holds the start and the end: the end's colour wins
  // (it is set last), y is a crossed star.
  const stars = pathTint(path, new Map([["a", "x"], ["b", "x"], ["C", "y"], ["d", "x"]]));
  assert.equal(stars.get("y"), PATH_COLORS.hop);
  assert.equal(stars.get("x"), PATH_COLORS.target);
  assert.equal(stars.size, 6);
});

test("path overlay: the reverse path is drawn only when there is no forward one", () => {
  const p: TracePath = { hops: 1, confidence: 1, steps: [step("a", null), step("b")] };
  const base = { source: { query: "", matches: [] }, target: { query: "", matches: [] }, max_hops: 6, searched_hops: 6, edge_types: ["CALLS"], truncated: false, elapsed_ms: 1, error: "" };
  const none: TraceResult = { ...base, paths: [], reverse: p };
  assert.equal(firstShown(none), -1);
  assert.equal(pickPath(none, -1), p);
  const some: TraceResult = { ...base, paths: [p], reverse: null };
  assert.equal(firstShown(some), 0);
  assert.equal(pickPath(some, 0), p);
  assert.equal(pickPath(some, 3), null);
  assert.equal(pickPath(null, 0), null);
});

test("a graph without a definition says why, whatever the cause", () => {
  const at = { files: 3, read: 0, skipped: 0, endings: [[".md", 2], [".txt", 1]] as [string, number][], constants: 0, ignored: [], languages: ["Go", "Python"], languages_off: [], left_out: 0 };
  assert.deepEqual(whyEmpty(at), ["The build looked at 3 files (2 .md, 1 .txt). None is in a language that it knows.", "code-intel reads Go, Python."]);
  assert.deepEqual(whyEmpty({ ...at, files: 1, read: 1, constants: 2 }), ["The build read 1 file of code. No function and no class is defined there, only 2 constants."]);
  assert.equal(whyEmpty({ ...at, ignored: ["app.py"] }).at(-1), "Not read, because git ignores it: app.py.");
  assert.equal(whyEmpty({ ...at, ignored: ["a.py", "b.py", "c.py", "d.py", "src/"] }).at(-1), "Not read, because git ignores it: a.py, b.py, c.py and 2 more.");
  assert.deepEqual(whyEmpty({ ...at, skipped: 3, languages: ["Go"], languages_off: ["Python"] }), ["The build read no code: a setting kept 3 files from it.", "Switched off for this build: Python."]);
  assert.deepEqual(whyEmpty({ ...at, files: 0, left_out: 5 }), ["The build found no file to read.", "Left out by the project's own settings: 5 files."]);
});

test("a handful of nodes stands close together, and more nodes never get less room", () => {
  assert.ok(targetRadius(3) < 60);
  for (let n = 1; n < 300; n++) assert.ok(targetRadius(n + 1) >= targetRadius(n), String(n));
});

test("the dead-code list and its number are one: each flagged one is counted in its star or stands there by name", () => {
  const one = (name: string, status: DeadSymbol["status"], communityId: string | null) => ({ id: name, name, kind: "Function", file_path: "a.py", start_line: 1, status, reason: "", communityId });
  const flagged = [one("a", "dead", "star"), one("b", "suspected", "star"), one("c", "dead", "alone"), one("d", "deprecated", null), one("e", "dead", "other")];
  const { counts, others } = deadByStar(flagged, new Set(["star", "other"]));
  assert.deepEqual(counts, [{ id: "star", dead: 1, possibly: 1 }, { id: "other", dead: 1, possibly: 0 }]);
  assert.deepEqual(others.map((d) => d.name), ["c", "d"]);
  const stars = Array.from({ length: 450 }, (_, i) => `star ${i}`);
  assert.equal(deadByStar(stars.map((s) => one(s, "dead", s)), new Set(stars)).counts.length, 450);
});

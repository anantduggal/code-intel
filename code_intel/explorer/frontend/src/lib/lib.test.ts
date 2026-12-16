// Run with `npm test` (node --test; Node strips the TypeScript types).
import { test } from "node:test";
import assert from "node:assert/strict";
import { decodeHash, encodeHash } from "./hash.ts";
import { computeLayout, extendLayout, fibonacciShell } from "./layout.ts";
import { lightenTowardWhite, regionsFor, stellarColor } from "./colors.ts";
import { cypherForIds, cypherString, ID_CHUNK } from "../api/rpc.ts";
import { firstShown, pathEdgeKeys, pathHops, pathTint, pickPath } from "./path.ts";
import { PATH_COLORS } from "./colors.ts";
import type { GraphData, GraphNode, TracePath, TraceResult, TraceStep } from "./types";

test("hash routing round-trips galaxy, community and selected node", () => {
  assert.deepEqual(decodeHash(""), { view: { kind: "galaxy" }, nodeId: null });
  assert.deepEqual(decodeHash("#/"), { view: { kind: "galaxy" }, nodeId: null });
  const view = { kind: "community" as const, communityId: "community:7:Community" };
  const node = "pkg/a.py:run:Function";
  const h = encodeHash(view, node);
  assert.deepEqual(decodeHash(h), { view, nodeId: node });
  assert.equal(encodeHash({ kind: "galaxy" }), "#/");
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
  return { id, name: id, kind: "Function", file: "a.py", line: 1, end_line: 2, is_test: false, via, call_line: null, edge_confidence: 1 };
}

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

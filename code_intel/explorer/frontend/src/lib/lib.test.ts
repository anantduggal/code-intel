// Run with `npm test` (node --test; Node strips the TypeScript types).
import { test } from "node:test";
import assert from "node:assert/strict";
import { decodeHash, encodeHash } from "./hash.ts";
import { computeLayout, extendLayout, fibonacciShell } from "./layout.ts";
import { lightenTowardWhite, regionsFor, stellarColor } from "./colors.ts";
import { cypherString } from "../api/rpc.ts";
import type { GraphData, GraphNode } from "./types";

test("hash routing round-trips galaxy, community and selected node", () => {
  assert.deepEqual(decodeHash(""), { view: { kind: "galaxy" }, nodeId: null });
  assert.deepEqual(decodeHash("#/"), { view: { kind: "galaxy" }, nodeId: null });
  const view = { kind: "community" as const, communityId: "community:7:Community" };
  const node = "pkg/a.py:run:Function";
  const h = encodeHash(view, node);
  assert.deepEqual(decodeHash(h), { view, nodeId: node });
  assert.equal(encodeHash({ kind: "galaxy" }), "#/");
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

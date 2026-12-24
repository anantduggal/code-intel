// The backend returns no 3D coordinates, so views are laid out here with d3-force-3d.
import { forceCenter, forceCollide, forceLink, forceManyBody, forceSimulation } from "d3-force-3d";
import { hashString } from "./colors.ts";
import type { GraphData, GraphEdge, GraphNode } from "./types";

interface SimNode {
  id: string;
  x: number;
  y: number;
  z: number;
  fx?: number | null;
  fy?: number | null;
  fz?: number | null;
}

/** Deterministic point on a sphere of radius r, from the id's hash. */
export function seededPoint(id: string, r: number): [number, number, number] {
  const h1 = hashString(id), h2 = hashString(id + "#");
  const u = (h1 % 100_000) / 100_000, v = (h2 % 100_000) / 100_000;
  const theta = 2 * Math.PI * u;
  const phi = Math.acos(2 * v - 1);
  return [r * Math.sin(phi) * Math.cos(theta), r * Math.sin(phi) * Math.sin(theta), r * Math.cos(phi)];
}

/** Room for n nodes. A handful stands close together, so that the camera comes near enough to read their names. */
export function targetRadius(n: number): number {
  return n < 8 ? 15 * n : 60 * Math.cbrt(n);
}

export function ticksFor(n: number): number {
  return n > 4000 ? 55 : n > 1200 ? 90 : n > 400 ? 140 : 220;
}

function links(nodes: SimNode[], edges: GraphEdge[]) {
  const ids = new Set(nodes.map((n) => n.id));
  return edges
    .filter((e) => e.source !== e.target && ids.has(e.source) && ids.has(e.target))
    .map((e) => ({ source: e.source, target: e.target, weight: e.weight ?? 1 }));
}

function rescale(nodes: SimNode[], radius: number) {
  if (nodes.length === 0) return;
  let cx = 0, cy = 0, cz = 0;
  for (const n of nodes) { cx += n.x; cy += n.y; cz += n.z; }
  cx /= nodes.length; cy /= nodes.length; cz /= nodes.length;
  let maxR = 0;
  for (const n of nodes) {
    n.x -= cx; n.y -= cy; n.z -= cz;
    maxR = Math.max(maxR, Math.hypot(n.x, n.y, n.z));
  }
  const s = maxR > 0 ? radius / maxR : 1;
  for (const n of nodes) { n.x *= s; n.y *= s; n.z *= s; }
}

export function computeLayout(data: GraphData): GraphData {
  const n = data.nodes.length;
  if (n === 0) return data;
  if (n === 1) return { ...data, nodes: [{ ...data.nodes[0], x: 0, y: 0, z: 0 }] };
  const radius = targetRadius(n);
  const sim: SimNode[] = data.nodes.map((node) => {
    const [x, y, z] = seededPoint(node.id, radius);
    return { id: node.id, x, y, z };
  });
  const maxW = Math.max(1, ...data.edges.map((e) => e.weight ?? 1));
  const simulation = forceSimulation(sim, 3)
    .force("charge", forceManyBody<SimNode>().strength(-140))
    .force("center", forceCenter<SimNode>(0, 0, 0))
    .force("collide", forceCollide<SimNode>(6))
    .force(
      "link",
      forceLink<SimNode, { source: string; target: string; weight: number }>(links(sim, data.edges))
        .id((d) => d.id)
        .distance(36)
        .strength((l) => 0.5 * Math.max(0.15, Math.sqrt((l.weight ?? 1) / maxW))),
    )
    .stop();
  simulation.tick(ticksFor(n));
  rescale(sim, radius);
  const pos = new Map(sim.map((s) => [s.id, s]));
  return {
    ...data,
    nodes: data.nodes.map((node) => {
      const p = pos.get(node.id)!;
      return { ...node, x: p.x, y: p.y, z: p.z };
    }),
  };
}

/**
 * Place newly streamed nodes into an existing layout without moving what is already on screen: each new node
 * starts next to a placed neighbour (or on the outer shell) and settles with the old nodes pinned.
 */
export function extendLayout(placed: GraphNode[], fresh: GraphNode[], edges: GraphEdge[]): GraphNode[] {
  if (fresh.length === 0) return [];
  const byId = new Map(placed.map((p) => [p.id, p]));
  const neighbour = new Map<string, GraphNode>();
  for (const e of edges) {
    const a = byId.get(e.source), b = byId.get(e.target);
    if (a && !neighbour.has(e.target)) neighbour.set(e.target, a);
    if (b && !neighbour.has(e.source)) neighbour.set(e.source, b);
  }
  let outer = 0;
  for (const p of placed) outer = Math.max(outer, Math.hypot(p.x, p.y, p.z));
  outer = Math.max(outer, targetRadius(placed.length + fresh.length) * 0.8);
  const pinned: SimNode[] = placed.map((p) => ({ id: p.id, x: p.x, y: p.y, z: p.z, fx: p.x, fy: p.y, fz: p.z }));
  const loose: SimNode[] = fresh.map((f) => {
    const nb = neighbour.get(f.id);
    const [jx, jy, jz] = seededPoint(f.id, nb ? 14 : outer * 1.05);
    return nb ? { id: f.id, x: nb.x + jx, y: nb.y + jy, z: nb.z + jz } : { id: f.id, x: jx, y: jy, z: jz };
  });
  const all = [...pinned, ...loose];
  forceSimulation(all, 3)
    .force("charge", forceManyBody<SimNode>().strength(-60).distanceMax(120))
    .force("collide", forceCollide<SimNode>(6))
    .force(
      "link",
      forceLink<SimNode, { source: string; target: string; weight: number }>(links(all, edges)).id((d) => d.id).distance(30).strength(0.4),
    )
    .stop()
    .tick(60);
  const pos = new Map(loose.map((s) => [s.id, s]));
  return fresh.map((f) => {
    const p = pos.get(f.id)!;
    return { ...f, x: p.x, y: p.y, z: p.z };
  });
}

/** Fibonacci-sphere shell of `count` points around a centre (used to bloom members around a star). */
export function fibonacciShell(center: [number, number, number], radius: number, count: number): [number, number, number][] {
  const out: [number, number, number][] = [];
  const golden = Math.PI * (3 - Math.sqrt(5));
  for (let i = 0; i < count; i++) {
    const y = 1 - (i / Math.max(1, count - 1)) * 2;
    const r = Math.sqrt(1 - y * y);
    const t = golden * i;
    out.push([center[0] + Math.cos(t) * r * radius, center[1] + y * radius, center[2] + Math.sin(t) * r * radius]);
  }
  return out;
}

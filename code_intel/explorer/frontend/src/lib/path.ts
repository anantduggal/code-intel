// The path overlay's pure parts: a traced path's hops as graph edges, its colours, and the edges to brighten.
import { PATH_COLORS } from "./colors.ts";
import type { GraphEdge, TracePath, TraceResult } from "./types";

/** The path drawn: an index into the result's paths, or -1 for the reverse path (offered when there is none). */
export function pickPath(result: TraceResult | null, shown: number): TracePath | null {
  if (!result) return null;
  return shown === -1 ? result.reverse : (result.paths[shown] ?? null);
}

/** Which path to draw first: the best one, else the reverse one when that is all there is. */
export function firstShown(result: TraceResult): number {
  return result.paths.length ? 0 : result.reverse ? -1 : 0;
}

/** Consecutive steps joined by the edge the tool followed (its "constructs" / "override" hops included). */
export function pathHops(path: TracePath): GraphEdge[] {
  return path.steps.slice(1).map((s, i) => ({ source: path.steps[i].id, target: s.id, type: s.via ?? "CALLS" }));
}

/** Keys (`source|target`) of the hops, for the edge renderer's emphasis set. */
export function pathEdgeKeys(path: TracePath): Set<string> {
  return new Set(pathHops(path).map((e) => `${e.source}|${e.target}`));
}

/**
 * Tint per id: the start, the end and the steps between. With `communityOf` (the galaxy), each community the path
 * crosses lights up too: in the start's or the end's colour when it holds one of those, else as a step.
 */
export function pathTint(path: TracePath, communityOf: Map<string, string> | null): Map<string, string> {
  const m = new Map<string, string>();
  const last = path.steps.length - 1;
  path.steps.forEach((s, i) => {
    const c = i === 0 ? PATH_COLORS.source : i === last ? PATH_COLORS.target : PATH_COLORS.hop;
    m.set(s.id, c);
    const cid = communityOf?.get(s.id);
    if (cid && (i === 0 || i === last || !m.has(cid))) m.set(cid, c);
  });
  return m;
}

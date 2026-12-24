// The single data brain: the only module that asks the graph. Every view is laid out before it is returned.
import { useCallback, useEffect, useRef, useState } from "react";
import { ask, callTool } from "@/api/rpc";
import { colorForLabel, getRepoColor, lightenTowardWhite, regionsFor, stellarColor } from "@/lib/colors";
import { computeLayout } from "@/lib/layout";
import type {
  ChangesResult,
  CommunitySummary,
  DeadStatus,
  DeadSymbol,
  GraphData,
  GraphEdge,
  GraphNode,
  GraphTotals,
  ImpactResult,
  LookedAt,
  NodeConnection,
  NodeInfo,
  OutsideGroups,
  SearchHit,
  TraceResult,
  View,
} from "@/lib/types";

// Sizes measured on django 5.1 (50k nodes; 9,541 communities, the largest 3,451 members).
export const GALAXY_LIMIT = 6000;
/**
 * Communities under 3 members are not drawn as stars: on django 9,287 of the 9,541 are singletons or pairs
 * (27% of members). As stars they would be 37x the 254 that carry structure, a speckle that hides it. Their
 * members are drawn beside the stars (fetchOutside).
 */
export const GALAXY_MIN_MEMBERS = 3;
/** Nodes beside the stars, files among them: as many as get a name each. */
export const OUTSIDE_ROOM = 80;
export const GALAXY_EDGE_LIMIT = 5000;
/**
 * A drill shows the hubs first and streams the rest: the first 300 (degree order) arrive in 0.7-1.2 s on django
 * (2 runs), each further page of 400 in 0.2-0.3 s. Only 14 django communities have more than 300 members.
 */
export const COMMUNITY_FIRST_PAGE = 300;
export const REVEAL_MEMBER_LIMIT = 400;
/** Auto-streaming stops at 1200 (8 django communities are bigger); "Load more" goes on from there. */
export const COMMUNITY_NODE_LIMIT = 1200;
/** Members bloomed around a focused star in the galaxy: its hubs, enough to read the star's shape. */
export const BLOOM_MEMBER_LIMIT = 60;
const CONNECTION_LIMIT = 500;
const EDGE_TOUCH_LIMIT = 5000;

function num(v: unknown): number {
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : 0;
}

/** Community metadata stores some lists as Python reprs ("['a', 'b']"); accept both forms. */
export function parseList(v: unknown): string[] {
  if (Array.isArray(v)) return v.map(String);
  if (typeof v !== "string" || !v) return [];
  try {
    const parsed = JSON.parse(v);
    if (Array.isArray(parsed)) return parsed.map(String);
  } catch {
    /* python repr */
  }
  return [...v.matchAll(/'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"/g)].map((m) => m[1] ?? m[2]);
}

function parseMeta(v: unknown): Record<string, unknown> {
  if (v && typeof v === "object") return v as Record<string, unknown>;
  if (typeof v !== "string" || !v) return {};
  try {
    return JSON.parse(v) as Record<string, unknown>;
  } catch {
    return {};
  }
}

// ---------------------------------------------------------------------------------------------------------------
// Fetchers

let totalsPromise: Promise<GraphTotals> | null = null;

/** The honest denominators behind the HUD; cached, and cleared on error so a retry can succeed. */
export function fetchGraphTotals(): Promise<GraphTotals> {
  if (!totalsPromise) {
    totalsPromise = ask<GraphTotals>("totals");
    totalsPromise.catch(() => {
      totalsPromise = null;
    });
  }
  return totalsPromise;
}

let communitiesPromise: Promise<CommunitySummary[]> | null = null;

export function fetchCommunities(): Promise<CommunitySummary[]> {
  if (!communitiesPromise) {
    communitiesPromise = ask<{ id: string; name: string; metadata: unknown; members: number }[]>("communities", {
      min_members: GALAXY_MIN_MEMBERS,
      limit: GALAXY_LIMIT,
    }).then((rows) => {
      const metas = rows.map((r) => parseMeta(r.metadata));
      const dirs = metas.map((m) => parseList(m.directories));
      const regions = regionsFor(dirs);
      return rows.map((r, i) => ({
        id: r.id,
        name: r.name || r.id,
        memberCount: num(r.members),
        region: regions[i],
        topSymbols: parseList(metas[i].top_symbols).slice(0, 8),
        directories: dirs[i].slice(0, 6),
      }));
    });
    communitiesPromise.catch(() => {
      communitiesPromise = null;
    });
  }
  return communitiesPromise;
}

export function communitySize(members: number): number {
  return 1.5 + 0.9 * Math.cbrt(members);
}

/**
 * What no star holds, so that the first view shows all of the graph: each definition by name while they fit in
 * OUTSIDE_ROOM, else their files, else folders. The server chooses (its `outside_groups` branch). With `inside`, the files
 * of such a folder: what it opens to.
 */
export async function fetchOutside(inside: string[] = []): Promise<{ nodes: GraphNode[]; edges: GraphEdge[]; count: number; lookedAt?: LookedAt }> {
  const found = await callTool<OutsideGroups>("outside_groups", { min_members: GALAXY_MIN_MEMBERS, room: OUTSIDE_ROOM, inside });
  const degree = new Map<string, number>();
  for (const e of found.edges) for (const id of [e.source, e.target]) degree.set(id, (degree.get(id) ?? 0) + (e.weight ?? 1));
  const nodes = found.nodes.map((n): GraphNode => {
    const holds = n.kind === "File" || n.kind === "Folder";
    const node = { ...memberNode({ ...n, start_line: n.start_line ?? 0, degree: degree.get(n.id) ?? 0 }), named: true };
    return holds ? { ...node, size: communitySize(n.count), color: colorForLabel(n.kind), memberCount: n.count, files: n.files.length ? n.files : undefined } : node;
  });
  return { nodes, edges: found.edges, count: found.count, lookedAt: found.looked_at ?? undefined };
}

export async function fetchGalaxy(): Promise<GraphData> {
  const [communities, outside] = await Promise.all([fetchCommunities(), fetchOutside()]);
  const ids = new Set(communities.map((c) => c.id));
  const maxMembers = Math.max(2, ...communities.map((c) => c.memberCount));
  const nodes: GraphNode[] = communities.map((c) => ({
    id: c.id,
    x: 0,
    y: 0,
    z: 0,
    label: "Community",
    name: c.name,
    size: communitySize(c.memberCount),
    color: lightenTowardWhite(getRepoColor(c.region), 0.12 + 0.55 * (Math.log(c.memberCount) / Math.log(maxMembers))),
    isCommunity: true,
    memberCount: c.memberCount,
    region: c.region,
  }));
  const rows = await ask<{ source: string; target: string; weight: number }[]>("community_links", { limit: GALAXY_EDGE_LIMIT });
  // Fold a->b and b->a into one weighted, undirected edge.
  const merged = new Map<string, GraphEdge>();
  for (const r of rows) {
    if (!ids.has(r.source) || !ids.has(r.target)) continue;
    const [s, t] = r.source < r.target ? [r.source, r.target] : [r.target, r.source];
    const key = `${s}|${t}`;
    const e = merged.get(key);
    if (e) e.weight = (e.weight ?? 0) + num(r.weight);
    else merged.set(key, { source: s, target: t, type: "LINKS", weight: num(r.weight) });
  }
  const all = [...nodes, ...outside.nodes];
  const data = computeLayout({ nodes: all, edges: [...merged.values(), ...outside.edges], total_nodes: all.length });
  return { ...data, outside: { nodes: data.nodes.slice(nodes.length), count: outside.count }, lookedAt: outside.lookedAt };
}

export interface MemberPage {
  nodes: GraphNode[];
  total: number | null;
}

function memberNode(r: { id: string; name: string; kind: string; file_path: string; start_line: number; degree: number }): GraphNode {
  const degree = num(r.degree);
  return {
    id: r.id,
    x: 0,
    y: 0,
    z: 0,
    label: r.kind,
    name: r.name,
    file_path: r.file_path,
    start_line: r.start_line,
    degree,
    size: 1.1 + Math.min(4.5, Math.sqrt(degree) * 0.55),
    color: stellarColor(degree),
  };
}

/** Members of a community by structural degree, one page at a time. */
export async function fetchCommunityMembers(
  communityId: string,
  { offset, limit }: { offset: number; limit: number },
): Promise<MemberPage> {
  const page = await ask<{ members: Parameters<typeof memberNode>[0][]; total: number }>("members", { community: communityId, offset, limit });
  return { nodes: page.members.map(memberNode), total: page.total };
}

/** Structural edges touching `fresh` whose other end is in `shown` (fresh included). */
export async function fetchEdgesTouching(fresh: string[], shown: Set<string>): Promise<GraphEdge[]> {
  if (fresh.length === 0) return [];
  const rows = await ask<{ source: string; target: string; type: string }[]>("links_of", { ids: fresh, limit: 2 * EDGE_TOUCH_LIMIT });
  return rows
    .filter((r) => r.source !== r.target && shown.has(r.source) && shown.has(r.target))
    .map((r) => ({ ...r, weight: 1 }));
}

export async function fetchCommunityGraph(communityId: string): Promise<{ data: GraphData; total: number }> {
  const page = await fetchCommunityMembers(communityId, { offset: 0, limit: COMMUNITY_FIRST_PAGE });
  const shown = new Set(page.nodes.map((n) => n.id));
  const edges = await fetchEdgesTouching([...shown], shown);
  const total = page.total ?? page.nodes.length;
  return { data: computeLayout({ nodes: page.nodes, edges, total_nodes: total }), total };
}

export function fetchNodeConnections(id: string): Promise<NodeConnection[]> {
  return ask<NodeConnection[]>("connections", { id, limit: CONNECTION_LIMIT });
}

export async function fetchNodeInfo(id: string): Promise<NodeInfo | null> {
  const r = await ask<(Omit<NodeInfo, "metadata"> & { metadata: unknown }) | null>("node", { id });
  return r && { ...r, metadata: parseMeta(r.metadata) };
}

/** Degree for nodes pulled in from outside the current view (1-hop expansion, navigation). */
export async function fetchDegrees(ids: string[]): Promise<Map<string, number>> {
  if (ids.length === 0) return new Map();
  const rows = await ask<{ id: string; degree: number }[]>("degrees", { ids });
  return new Map(rows.map((r) => [r.id, num(r.degree)]));
}

export function connectionNode(c: NodeConnection, degree = 0): GraphNode {
  return memberNode({ id: c.id, name: c.name, kind: c.kind, file_path: c.file_path, start_line: 0, degree });
}

/**
 * Name resolution for the search box: the server's search engine (exact-name pinning + BM25) through the bridge's
 * `query` branch; a match on the name when the graph has no search index. Hits come back with their community.
 */
export async function searchSymbols(text: string, limit = 12): Promise<SearchHit[]> {
  const q = text.trim();
  if (!q) return [];
  let ids: string[] = [];
  try {
    const hits = await callTool<{ node_id: string }[]>("query", { query: q, top_k: limit });
    if (Array.isArray(hits)) ids = hits.map((h) => h.node_id);
  } catch {
    /* no search index: ask for the name */
  }
  if (ids.length === 0) ids = await ask<string[]>("named", { text: q, limit });
  if (ids.length === 0) return [];
  const rows = await ask<SearchHit[]>("with_communities", { ids });
  const byId = new Map(rows.map((r) => [r.id, r]));
  return ids.flatMap((id) => {
    const r = byId.get(id);
    if (!r) return [];
    return [{
      id: r.id,
      name: r.name,
      kind: r.kind,
      file_path: r.file_path,
      start_line: r.start_line,
      communityId: r.kind === "Community" ? r.id : r.communityId,
      communityName: r.kind === "Community" ? r.name : r.communityName,
    }];
  });
}

/** The blast radius, straight from the server's `impact` tool BFS (same tiers an agent sees). */
export async function fetchImpact(id: string, maxDepth = 3): Promise<ImpactResult> {
  return callTool<ImpactResult>("impact", { symbol_id: id, max_depth: maxDepth });
}

/**
 * A diff's blast radius from the bridge's `changes` branch: the diff_impact tool's own pieces, as lists. `ref` is
 * anything diff_impact takes ("HEAD~1", "main...HEAD"); "" means uncommitted work against HEAD. A bad ref throws
 * with the server's message, which names the accepted forms.
 */
export async function fetchChanges(ref: string, maxDepth = 3): Promise<ChangesResult> {
  const r = await callTool<ChangesResult | { status: "bad_ref"; error: string }>("changes", { ref, max_depth: maxDepth });
  if (r.status !== "ok") throw new Error(r.error);
  return r;
}

/**
 * "Show path A→B" from the bridge's `trace` branch: the trace tool's own search and ranking, so the page draws the
 * paths an agent's `trace` call returns. Ids resolve exactly. `allEdges` follows the tool's dependency edges
 * (imports, extends, uses type, ...) as well as calls. No path is `paths: []`, with the shortest path the other way
 * in `reverse` when there is one; an argument the tool refuses, or an id not in the graph, throws with a message.
 */
export async function fetchTrace(source: string, target: string, allEdges = false): Promise<TraceResult> {
  const r = await callTool<TraceResult>("trace", { source, target, all_edges: allEdges });
  if (r.error) throw new Error(r.error);
  // An id with no match is not in the graph (it was rebuilt under the page): say so, not "no path".
  const missing = [r.source.matches.length ? "" : source, r.target.matches.length ? "" : target].filter(Boolean);
  if (missing.length) throw new Error(`Not in the graph: ${missing.join(", ")}. Reload the page after a rebuild.`);
  return r;
}

/** Each id's community, to tint the stars a diff (or a path) touches; every id, however many. */
export async function fetchCommunitiesOf(ids: string[]): Promise<Map<string, string>> {
  if (ids.length === 0) return new Map();
  const rows = await ask<SearchHit[]>("with_communities", { ids });
  return new Map(rows.flatMap((r) => (r.communityId ? [[r.id, r.communityId] as const] : [])));
}

let deadPromise: Promise<DeadSymbol[]> | null = null;

/** Every definition that the build flagged as dead or possibly dead, whatever community it is in, or in none, with the reason. */
export function fetchDead(): Promise<DeadSymbol[]> {
  if (!deadPromise) {
    deadPromise = ask<(Omit<DeadSymbol, "status" | "reason"> & { metadata: unknown })[]>("dead").then((rows) =>
      rows.map(({ metadata, ...symbol }) => {
        const m = parseMeta(metadata);
        return { ...symbol, status: (m.dead_status as DeadStatus) ?? "suspected", reason: String(m.dead_reason ?? "") };
      }),
    );
    deadPromise.catch(() => {
      deadPromise = null;
    });
  }
  return deadPromise;
}

// ---------------------------------------------------------------------------------------------------------------
// The hook

export interface GraphDataState {
  data: GraphData | null;
  loading: boolean;
  error: string | null;
  totalCount: number;
  totals: GraphTotals | null;
  reload: () => void;
  setData: React.Dispatch<React.SetStateAction<GraphData | null>>;
}

export function useGraphData(view: View): GraphDataState {
  const [data, setData] = useState<GraphData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [totalCount, setTotalCount] = useState(0);
  const [totals, setTotals] = useState<GraphTotals | null>(null);
  const [nonce, setNonce] = useState(0);
  const key = view.kind === "community" ? view.communityId : "galaxy";
  const keyRef = useRef(key);
  keyRef.current = key;

  useEffect(() => {
    fetchGraphTotals().then(setTotals, () => setTotals(null));
  }, [nonce]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    const load =
      key === "galaxy"
        ? fetchGalaxy().then((d) => ({ data: d, total: d.nodes.length }))
        : fetchCommunityGraph(key);
    load.then(
      (r) => {
        if (cancelled) return;
        setData(r.data);
        setTotalCount(r.total);
        setLoading(false);
      },
      (err: unknown) => {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : String(err));
        setLoading(false);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [key, nonce]);

  const reload = useCallback(() => {
    communitiesPromise = null;
    deadPromise = null;
    totalsPromise = null;
    setNonce((n) => n + 1);
  }, []);

  return { data, loading, error, totalCount, totals, reload, setData };
}

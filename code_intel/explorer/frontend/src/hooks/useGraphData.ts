// The single data brain: the only module that talks to cypher(). Every view is laid out before it is returned.
import { useCallback, useEffect, useRef, useState } from "react";
import { callTool, cypher, cypherAll, cypherForIds, cypherString } from "@/api/rpc";
import { colorForLabel, getRepoColor, lightenTowardWhite, regionsFor, stellarColor } from "@/lib/colors";
import { computeLayout } from "@/lib/layout";
import type {
  ChangesResult,
  CommunityDeadCount,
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

/** Community ids are validated before they are inlined into a query. */
export const COMMUNITY_ID_RE = /^community:[A-Za-z0-9_.-]+:Community$/;

/** Code-to-code edges: what makes a node a hub and what the scene draws. */
export const STRUCTURAL_EDGES = [
  "CALLS",
  "IMPORTS",
  "EXTENDS",
  "IMPLEMENTS",
  "USES_TYPE",
  "RENDERS",
  "USES_HOOK",
  "ROUTES_TO",
  "CALLS_ENDPOINT",
];
const STRUCTURAL_LIST = `[${STRUCTURAL_EDGES.map((t) => `'${t}'`).join(", ")}]`;
const MEMBER_OF = "[:CodeRelation {type: 'MEMBER_OF'}]";

function idList(ids: string[]): string {
  return `[${ids.map(cypherString).join(", ")}]`;
}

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
    totalsPromise = Promise.all([
      cypher<{ c: number }>("MATCH (n:CodeNode) RETURN count(n) AS c"),
      cypher<{ c: number }>("MATCH ()-[r:CodeRelation]->() RETURN count(r) AS c"),
      cypher<{ c: number }>("MATCH (c:CodeNode) WHERE c.kind = 'Community' RETURN count(c) AS c"),
    ]).then(([n, e, c]) => ({ nodes: num(n[0]?.c), edges: num(e[0]?.c), communities: num(c[0]?.c) }));
    totalsPromise.catch(() => {
      totalsPromise = null;
    });
  }
  return totalsPromise;
}

let communitiesPromise: Promise<CommunitySummary[]> | null = null;

export function fetchCommunities(): Promise<CommunitySummary[]> {
  if (!communitiesPromise) {
    communitiesPromise = cypherAll<{ id: string; name: string; metadata: unknown; members: number }>(
      `MATCH (m:CodeNode)-${MEMBER_OF}->(c:CodeNode) WITH c, count(m) AS members ` +
        `WHERE members >= ${GALAXY_MIN_MEMBERS} ` +
        "RETURN c.id AS id, c.name AS name, c.metadata AS metadata, members ORDER BY members DESC, id",
      GALAXY_LIMIT,
    ).then((rows) => {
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
  const rows = await cypherAll<{ source: string; target: string; weight: number }>(
    `MATCH (ca:CodeNode)<-${MEMBER_OF}-(a:CodeNode)-[r:CodeRelation]->(b:CodeNode)-${MEMBER_OF}->(cb:CodeNode) ` +
      `WHERE r.type IN ${STRUCTURAL_LIST} AND ca.id <> cb.id ` +
      "RETURN ca.id AS source, cb.id AS target, count(*) AS weight ORDER BY weight DESC, source, target",
    GALAXY_EDGE_LIMIT,
  );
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

/** Members of a community by structural degree, one page at a time; only the first page pays for the total. */
export async function fetchCommunityMembers(
  communityId: string,
  { offset, limit }: { offset: number; limit: number },
): Promise<MemberPage> {
  if (!COMMUNITY_ID_RE.test(communityId)) throw new Error(`Not a community id: ${communityId}`);
  const cid = cypherString(communityId);
  const [rows, total] = await Promise.all([
    cypher<{ id: string; name: string; kind: string; file_path: string; start_line: number; degree: number }>(
      `MATCH (m:CodeNode)-${MEMBER_OF}->(c:CodeNode {id: ${cid}}) ` +
        `OPTIONAL MATCH (m)-[r:CodeRelation]-(:CodeNode) WHERE r.type IN ${STRUCTURAL_LIST} ` +
        "WITH m, count(r) AS degree " +
        "RETURN m.id AS id, m.name AS name, m.kind AS kind, m.file_path AS file_path, m.start_line AS start_line, degree " +
        `ORDER BY degree DESC, id SKIP ${offset} LIMIT ${limit}`,
    ),
    offset === 0
      ? cypher<{ c: number }>(`MATCH (m:CodeNode)-${MEMBER_OF}->(c:CodeNode {id: ${cid}}) RETURN count(m) AS c`)
      : Promise.resolve(null),
  ]);
  return { nodes: rows.map(memberNode), total: total ? num(total[0]?.c) : null };
}

/** Structural edges touching `fresh` whose other end is in `shown` (fresh included). */
export async function fetchEdgesTouching(fresh: string[], shown: Set<string>): Promise<GraphEdge[]> {
  if (fresh.length === 0) return [];
  const list = idList(fresh);
  const ret = "RETURN a.id AS source, b.id AS target, r.type AS type, count(*) AS weight ORDER BY source, target, type";
  const [out, inn] = await Promise.all([
    cypherAll<{ source: string; target: string; type: string; weight: number }>(
      `MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE a.id IN ${list} AND r.type IN ${STRUCTURAL_LIST} ${ret}`,
      EDGE_TOUCH_LIMIT,
    ),
    cypherAll<{ source: string; target: string; type: string; weight: number }>(
      `MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE b.id IN ${list} AND r.type IN ${STRUCTURAL_LIST} ${ret}`,
      EDGE_TOUCH_LIMIT,
    ),
  ]);
  const seen = new Set<string>();
  const edges: GraphEdge[] = [];
  for (const r of [...out, ...inn]) {
    if (r.source === r.target || !shown.has(r.source) || !shown.has(r.target)) continue;
    const key = `${r.source}|${r.target}|${r.type}`;
    if (seen.has(key)) continue;
    seen.add(key);
    edges.push({ source: r.source, target: r.target, type: r.type, weight: num(r.weight) });
  }
  return edges;
}

export async function fetchCommunityGraph(communityId: string): Promise<{ data: GraphData; total: number }> {
  const page = await fetchCommunityMembers(communityId, { offset: 0, limit: COMMUNITY_FIRST_PAGE });
  const shown = new Set(page.nodes.map((n) => n.id));
  const edges = await fetchEdgesTouching([...shown], shown);
  const total = page.total ?? page.nodes.length;
  return { data: computeLayout({ nodes: page.nodes, edges, total_nodes: total }), total };
}

export async function fetchNodeConnections(id: string): Promise<NodeConnection[]> {
  const nid = cypherString(id);
  const cols = "r.type AS type, m.id AS id, m.name AS name, m.kind AS kind, m.file_path AS file_path";
  const [out, inn] = await Promise.all([
    cypher<Omit<NodeConnection, "direction">>(
      `MATCH (n:CodeNode {id: ${nid}})-[r:CodeRelation]->(m:CodeNode) WHERE r.type <> 'MEMBER_OF' ` +
        `RETURN ${cols} ORDER BY type, name LIMIT ${CONNECTION_LIMIT}`,
    ),
    cypher<Omit<NodeConnection, "direction">>(
      `MATCH (n:CodeNode {id: ${nid}})<-[r:CodeRelation]-(m:CodeNode) WHERE r.type <> 'MEMBER_OF' ` +
        `RETURN ${cols} ORDER BY type, name LIMIT ${CONNECTION_LIMIT}`,
    ),
  ]);
  return [
    ...out.map((c) => ({ ...c, direction: "out" as const })),
    ...inn.map((c) => ({ ...c, direction: "in" as const })),
  ];
}

export async function fetchNodeInfo(id: string): Promise<NodeInfo | null> {
  const rows = await cypher<{
    id: string; name: string; kind: string; file_path: string; start_line: number | null; end_line: number | null;
    docstring: string | null; repo: string | null; metadata: unknown; cid: string | null; cname: string | null;
  }>(
    `MATCH (n:CodeNode {id: ${cypherString(id)}}) OPTIONAL MATCH (n)-${MEMBER_OF}->(c:CodeNode) ` +
      "RETURN n.id AS id, n.name AS name, n.kind AS kind, n.file_path AS file_path, n.start_line AS start_line, " +
      "n.end_line AS end_line, n.docstring AS docstring, n.repo AS repo, n.metadata AS metadata, " +
      "c.id AS cid, c.name AS cname LIMIT 1",
  );
  const r = rows[0];
  if (!r) return null;
  return {
    id: r.id,
    name: r.name,
    kind: r.kind,
    file_path: r.file_path,
    start_line: r.start_line,
    end_line: r.end_line,
    docstring: r.docstring,
    repo: r.repo,
    metadata: parseMeta(r.metadata),
    communityId: r.cid,
    communityName: r.cname,
  };
}

/** Degree for nodes pulled in from outside the current view (1-hop expansion, navigation). */
export async function fetchDegrees(ids: string[]): Promise<Map<string, number>> {
  if (ids.length === 0) return new Map();
  const rows = await cypher<{ id: string; degree: number }>(
    `MATCH (m:CodeNode) WHERE m.id IN ${idList(ids)} ` +
      `OPTIONAL MATCH (m)-[r:CodeRelation]-(:CodeNode) WHERE r.type IN ${STRUCTURAL_LIST} ` +
      "RETURN m.id AS id, count(r) AS degree LIMIT 1000",
  );
  return new Map(rows.map((r) => [r.id, num(r.degree)]));
}

export function connectionNode(c: NodeConnection, degree = 0): GraphNode {
  return memberNode({ id: c.id, name: c.name, kind: c.kind, file_path: c.file_path, start_line: 0, degree });
}

/**
 * Name resolution for the search box: the server's search engine (exact-name pinning + BM25) through the bridge's
 * `query` branch; a cypher name match when the graph has no search index. Hits come back with their community.
 */
export async function searchSymbols(text: string, limit = 12): Promise<SearchHit[]> {
  const q = text.trim();
  if (!q) return [];
  let ids: string[] = [];
  try {
    const hits = await callTool<{ node_id: string }[]>("query", { query: q, top_k: limit });
    if (Array.isArray(hits)) ids = hits.map((h) => h.node_id);
  } catch {
    /* no search index: fall back to cypher */
  }
  if (ids.length === 0) {
    const rows = await cypher<{ id: string }>(
      `MATCH (n:CodeNode) WHERE lower(n.name) CONTAINS lower(${cypherString(q)}) ` +
        `RETURN n.id AS id ORDER BY size(n.name), id LIMIT ${limit}`,
    );
    ids = rows.map((r) => r.id);
  }
  if (ids.length === 0) return [];
  const rows = await cypher<{
    id: string; name: string; kind: string; file_path: string; start_line: number | null; cid: string | null; cname: string | null;
  }>(
    `MATCH (n:CodeNode) WHERE n.id IN ${idList(ids)} OPTIONAL MATCH (n)-${MEMBER_OF}->(c:CodeNode) ` +
      "RETURN n.id AS id, n.name AS name, n.kind AS kind, n.file_path AS file_path, n.start_line AS start_line, " +
      "c.id AS cid, c.name AS cname",
  );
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
      communityId: r.kind === "Community" ? r.id : r.cid,
      communityName: r.kind === "Community" ? r.name : r.cname,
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

/** Each id's community, to tint the stars a diff (or a path) touches; every id, however many (see cypherForIds). */
export async function fetchCommunitiesOf(ids: string[]): Promise<Map<string, string>> {
  const rows = await cypherForIds<{ id: string; community: string }>(
    ids,
    (list) => `MATCH (n:CodeNode)-${MEMBER_OF}->(c:CodeNode) WHERE n.id IN ${list} RETURN n.id AS id, c.id AS community ORDER BY id`,
  );
  return new Map(rows.map((r) => [r.id, r.community]));
}

/**
 * The dead_code tool's own filter, as cypher: Function / Class / Method nodes with a dead_reason whose dead_status is
 * dead (confirmed) or suspected / deprecated (possibly dead).
 */
const DEAD_FILTER =
  "n.kind IN ['Function', 'Class', 'Method'] AND n.metadata CONTAINS '\"dead_reason\"' AND (" +
  ["dead", "suspected", "deprecated"].map((s) => `n.metadata CONTAINS '"dead_status": "${s}"'`).join(" OR ") +
  ")";
const IS_DEAD = `n.metadata CONTAINS '"dead_status": "dead"'`;

let deadCountsPromise: Promise<CommunityDeadCount[]> | null = null;

/** Confirmed / possibly dead members per community (for tinting the galaxy). */
export function fetchDeadCounts(): Promise<CommunityDeadCount[]> {
  if (!deadCountsPromise) {
    deadCountsPromise = cypherAll<{ id: string; dead: number; flagged: number }>(
      `MATCH (n:CodeNode)-${MEMBER_OF}->(c:CodeNode) WHERE ${DEAD_FILTER} ` +
        `RETURN c.id AS id, sum(CASE WHEN ${IS_DEAD} THEN 1 ELSE 0 END) AS dead, count(n) AS flagged ORDER BY flagged DESC, id`,
      GALAXY_LIMIT,
    ).then((rows) => rows.map((r) => ({ id: r.id, dead: num(r.dead), possibly: num(r.flagged) - num(r.dead) })));
    deadCountsPromise.catch(() => {
      deadCountsPromise = null;
    });
  }
  return deadCountsPromise;
}

/** Dead and possibly-dead members of one community, with the reason the build gave. */
export async function fetchDeadMembers(communityId: string, limit = 1000): Promise<DeadSymbol[]> {
  if (!COMMUNITY_ID_RE.test(communityId)) throw new Error(`Not a community id: ${communityId}`);
  const rows = await cypher<{ id: string; name: string; kind: string; file_path: string; start_line: number | null; metadata: unknown }>(
    `MATCH (n:CodeNode)-${MEMBER_OF}->(c:CodeNode {id: ${cypherString(communityId)}}) WHERE ${DEAD_FILTER} ` +
      "RETURN n.id AS id, n.name AS name, n.kind AS kind, n.file_path AS file_path, n.start_line AS start_line, " +
      `n.metadata AS metadata ORDER BY file_path, start_line LIMIT ${limit}`,
  );
  return rows.map((r) => {
    const m = parseMeta(r.metadata);
    return {
      id: r.id,
      name: r.name,
      kind: r.kind,
      file_path: r.file_path,
      start_line: r.start_line,
      status: (m.dead_status as DeadStatus) ?? "suspected",
      reason: String(m.dead_reason ?? ""),
    };
  });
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
    deadCountsPromise = null;
    totalsPromise = null;
    setNonce((n) => n + 1);
  }, []);

  return { data, loading, error, totalCount, totals, reload, setData };
}

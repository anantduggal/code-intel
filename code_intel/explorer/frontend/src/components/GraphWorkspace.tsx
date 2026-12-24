import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, GitCompareArrows, Loader2, RefreshCw, Route, Skull, X } from "lucide-react";
import {
  BLOOM_MEMBER_LIMIT,
  COMMUNITY_FIRST_PAGE,
  COMMUNITY_NODE_LIMIT,
  REVEAL_MEMBER_LIMIT,
  connectionNode,
  fetchCommunities,
  fetchCommunityMembers,
  fetchChanges,
  fetchCommunitiesOf,
  fetchDead,
  fetchDegrees,
  fetchEdgesTouching,
  fetchImpact,
  fetchNodeConnections,
  fetchNodeInfo,
  fetchOutside,
  fetchTrace,
  useGraphData,
} from "@/hooks/useGraphData";
import { DEAD_COLORS, IMPACT_COLORS, PATH_COLORS, deadShareColor, getRepoColor } from "@/lib/colors";
import { deadByStar } from "@/lib/dead";
import { whyEmpty } from "@/lib/empty";
import { nameFromId, overlayKey } from "@/lib/hash";
import { extendLayout, fibonacciShell, seededPoint } from "@/lib/layout";
import { firstShown, pathEdgeKeys, pathHops, pathTint, pickPath } from "@/lib/path";
import type { ChangesResult, CommunityDeadCount, CommunitySummary, DeadSymbol, FocusRequest, GraphData, GraphEdge, GraphNode, ImpactResult, ImpactSymbol, NodeConnection, Overlay, TracePath, TraceResult, View } from "@/lib/types";
import { cn, formatCount } from "@/lib/utils";
import { ErrorBoundary } from "./ErrorBoundary";
import { FilterPanel } from "./FilterPanel";
import { GalaxyNav } from "./GalaxyNav";
import { GraphScene, computeCameraTarget, computeNodeFocusTarget, type CameraTarget } from "./GraphScene";
import { ImpactSection } from "./ImpactSection";
import { ChangesPanel } from "./ChangesPanel";
import { DeadCodePanel } from "./DeadCodePanel";
import { Legend } from "./Legend";
import { NodeDetailPanel } from "./NodeDetailPanel";
import { Sidebar } from "./Sidebar";
import { PathSection, TracePanel } from "./TracePanel";

const LEFT_W = 280;
const RIGHT_W = 330;
const MAX_RENDERED_NODES = 80_000;
const MAX_REVEALED = 6;
const EXPAND_LIMIT = 60;
/** Blast-radius symbols pulled into the view when they are not on screen (highest-confidence first). */
const IMPACT_PULL_LIMIT = 150;

/** Off-screen dead members pulled into a community view when the overlay turns on. */
const DEAD_PULL_LIMIT = 300;

interface DeadState {
  counts: CommunityDeadCount[] | null;
  members: DeadSymbol[] | null;
  loading: boolean;
  error: string | null;
}

/** Off-screen changed / at-risk members of the open community pulled in when the changes overlay loads. */
const CHANGES_PULL_LIMIT = 300;
const TIER_RANK = { "MAY NEED TESTING": 1, "LIKELY AFFECTED": 2, "WILL BREAK": 3 } as const;

interface ChangesState {
  ref: string;
  result: ChangesResult | null;
  communityOf: Map<string, string> | null;
  loading: boolean;
  error: string | null;
}

interface TraceEnd {
  id: string;
  name: string;
}

interface TraceState {
  source: TraceEnd;
  /** null while the start is picked and the end is not. */
  target: TraceEnd | null;
  allEdges: boolean;
  result: TraceResult | null;
  /** The path drawn: an index into result.paths, or -1 for the reverse path. */
  shown: number;
  communityOf: Map<string, string> | null;
  loading: boolean;
  error: string | null;
}

/** Hop types the trace tool makes up (class -> its constructor, a base method -> an override): not graph edges. */
const SYNTHETIC_HOPS = new Set(["constructs", "override"]);

function shownPath(t: TraceState | null): TracePath | null {
  return t ? pickPath(t.result, t.shown) : null;
}

interface ImpactState {
  seed: string;
  result: ImpactResult | null;
  loading: boolean;
  error: string | null;
}

interface Props {
  view: View;
  onDrill: (communityId: string, name?: string) => void;
  initialNodeId: string | null;
  onSelectedNodeChange: (id: string | null) => void;
  /** Select this node (from search); it is pulled into the view when it is not on screen. */
  focusRequest?: FocusRequest | null;
  /** The overlay open in the view before this one: opened again here once this view's data is in. */
  overlay?: Overlay;
  onOverlayChange?: (o: Overlay) => void;
}

/** Splice nodes/edges into live data, skipping ones already present. */
function mergeInto(d: GraphData, nodes: GraphNode[], edges: GraphEdge[]): GraphData {
  const have = new Set(d.nodes.map((n) => n.id));
  const freshNodes = nodes.filter((n) => !have.has(n.id));
  const edgeKey = (e: GraphEdge) => `${e.source}|${e.target}|${e.type}`;
  const haveE = new Set(d.edges.map(edgeKey));
  const freshEdges = edges.filter((e) => !haveE.has(edgeKey(e)));
  if (!freshNodes.length && !freshEdges.length) return d;
  return { ...d, nodes: [...d.nodes, ...freshNodes], edges: [...d.edges, ...freshEdges] };
}

export function GraphWorkspace({ view, onDrill, initialNodeId, onSelectedNodeChange, focusRequest, overlay, onOverlayChange }: Props) {
  const { data, loading, error, totalCount, totals, reload, setData } = useGraphData(view);
  const mode = view.kind;
  const [communities, setCommunities] = useState<CommunitySummary[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [hovered, setHovered] = useState<GraphNode | null>(null);
  const [highlighted, setHighlighted] = useState<Set<string> | null>(null);
  const [focusedCommunity, setFocusedCommunity] = useState<string | null>(null);
  const [cameraTarget, setCameraTarget] = useState<CameraTarget | null>(null);
  const [showLabels, setShowLabels] = useState(true);
  const [disabledLabels, setDisabledLabels] = useState<Set<string>>(new Set());
  const [disabledEdges, setDisabledEdges] = useState<Set<string>>(new Set());
  const [revealed, setRevealed] = useState<Set<string>>(new Set());
  const [streaming, setStreaming] = useState(false);
  const [loadedMembers, setLoadedMembers] = useState(0);
  const [impact, setImpact] = useState<ImpactState | null>(null);
  const impactRef = useRef<ImpactState | null>(null);
  impactRef.current = impact;
  const [dead, setDead] = useState<DeadState | null>(null);
  const deadRef = useRef<DeadState | null>(null);
  deadRef.current = dead;
  const [changes, setChanges] = useState<ChangesState | null>(null);
  const changesRef = useRef<ChangesState | null>(null);
  changesRef.current = changes;
  const [trace, setTrace] = useState<TraceState | null>(null);
  const traceRef = useRef<TraceState | null>(null);
  traceRef.current = trace;
  // The overlay to open again (see Props.overlay); cleared once it is.
  const carried = useRef<Overlay>(overlay ?? null);
  // The overlay this workspace has open (or is opening), as overlayKey. App's overlay with another key came from the
  // URL (back / forward, an edited link) and is opened here; with this key it is our own report coming back.
  const ownKey = useRef(overlayKey(overlay ?? null));

  const dataRef = useRef<GraphData | null>(null);
  dataRef.current = data;
  const membersByCommunity = useRef(new Map<string, string[]>());
  const pendingRef = useRef(new Set<string>());
  const loadedRef = useRef(0);
  const framedRef = useRef(false);
  const selectedRef = useRef<string | null>(null);
  selectedRef.current = selectedId;

  useEffect(() => {
    fetchCommunities().then(setCommunities, () => setCommunities([]));
  }, []);

  // ---- first frame: fly to fit, then honour a node id from the URL
  useEffect(() => {
    if (!data || framedRef.current) return;
    framedRef.current = true;
    const n = initialNodeId ? data.nodes.find((x) => x.id === initialNodeId) : undefined;
    if (initialNodeId && !n) void placeById(initialNodeId);
    setCameraTarget(n ? computeNodeFocusTarget(n, []) : computeCameraTarget(data.nodes));
    if (n) select(n, false);
    // A tiny community (an isolate) says little on its own: bring in the node's neighbours.
    if (n && mode === "community" && data.nodes.length < 3) void expandNeighbors(n);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data]);

  // ---- community mode: stream the rest of the members in pages ("bloom")
  const streamPage = useCallback(
    async (communityId: string, offset: number, limit: number): Promise<number> => {
      const page = await fetchCommunityMembers(communityId, { offset, limit });
      const cur = dataRef.current;
      if (!cur || page.nodes.length === 0) return 0;
      const have = new Set(cur.nodes.map((n) => n.id));
      const fresh = page.nodes.filter((n) => !have.has(n.id));
      const shown = new Set([...have, ...fresh.map((n) => n.id)]);
      const edges = await fetchEdgesTouching(fresh.map((n) => n.id), shown);
      const latest = dataRef.current ?? cur;
      const placed = extendLayout(latest.nodes, fresh, edges);
      setData((d) => (d ? mergeInto(d, placed, edges) : d));
      return page.nodes.length;
    },
    [setData],
  );

  useEffect(() => {
    if (mode !== "community" || !data || loadedRef.current) return;
    loadedRef.current = data.nodes.length;
    setLoadedMembers(data.nodes.length);
    if (data.nodes.length < COMMUNITY_FIRST_PAGE) return;
    let cancelled = false;
    (async () => {
      setStreaming(true);
      try {
        while (!cancelled && loadedRef.current < Math.min(totalCount, COMMUNITY_NODE_LIMIT)) {
          const got = await streamPage(view.communityId, loadedRef.current, REVEAL_MEMBER_LIMIT);
          if (got === 0) break;
          loadedRef.current += got;
          setLoadedMembers(loadedRef.current);
        }
      } finally {
        if (!cancelled) setStreaming(false);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, mode, totalCount]);

  const loadMore = useCallback(async () => {
    if (mode !== "community" || streaming) return;
    setStreaming(true);
    try {
      const got = await streamPage(view.communityId, loadedRef.current, REVEAL_MEMBER_LIMIT);
      loadedRef.current += got;
      setLoadedMembers(loadedRef.current);
    } finally {
      setStreaming(false);
    }
  }, [mode, streaming, streamPage, view]);

  // ---- galaxy mode: reveal a community's members around its star as the camera approaches
  const unloadCommunity = useCallback(
    (cid: string) => {
      const ids = membersByCommunity.current.get(cid);
      if (!ids) return;
      const keep = selectedRef.current;
      const drop = new Set(ids.filter((id) => id !== keep));
      membersByCommunity.current.delete(cid);
      setRevealed((r) => {
        const next = new Set(r);
        next.delete(cid);
        return next;
      });
      setData((d) => d && { ...d, nodes: d.nodes.filter((n) => !drop.has(n.id)), edges: d.edges.filter((e) => !drop.has(e.source) && !drop.has(e.target)) });
    },
    [setData],
  );

  const revealCommunity = useCallback(
    async (cid: string) => {
      if (membersByCommunity.current.has(cid) || pendingRef.current.has(cid)) return;
      const cur = dataRef.current;
      const star = cur?.nodes.find((n) => n.id === cid);
      if (!cur || !star || cur.nodes.length > MAX_RENDERED_NODES) return;
      pendingRef.current.add(cid);
      try {
        const page = await fetchCommunityMembers(cid, { offset: 0, limit: BLOOM_MEMBER_LIMIT });
        const have = new Set(dataRef.current?.nodes.map((n) => n.id));
        const fresh = page.nodes.filter((n) => !have.has(n.id));
        const shell = fibonacciShell([star.x, star.y, star.z], star.size * 2.2 + 10, fresh.length);
        const placed = fresh.map((n, i) => ({ ...n, x: shell[i][0], y: shell[i][1], z: shell[i][2], size: n.size * 0.55 }));
        const memberIds = new Set<string>();
        membersByCommunity.current.forEach((ids) => ids.forEach((id) => memberIds.add(id)));
        placed.forEach((n) => memberIds.add(n.id));
        const edges = await fetchEdgesTouching(placed.map((n) => n.id), memberIds);
        const orbit: GraphEdge[] = placed.map((n) => ({ source: n.id, target: cid, type: "MEMBER_OF", weight: 0.2 }));
        membersByCommunity.current.set(cid, placed.map((n) => n.id));
        setRevealed((r) => new Set(r).add(cid));
        setData((d) => (d ? mergeInto(d, placed, [...orbit, ...edges]) : d));
        setHighlighted((h) => (h && h.has(cid) ? new Set([...h, ...placed.map((n) => n.id)]) : h));
        // Window out the oldest reveals so the working set stays bounded.
        const order = [...membersByCommunity.current.keys()];
        for (const old of order.slice(0, Math.max(0, order.length - MAX_REVEALED))) if (old !== cid) unloadCommunity(old);
      } catch {
        /* a failed reveal just leaves the star as it was */
      } finally {
        pendingRef.current.delete(cid);
      }
    },
    [setData, unloadCommunity],
  );

  /** A node that stands for files opens to them: to their names, or again to files and folders. */
  const openFiles = useCallback(
    async (node: GraphNode) => {
      const found = await fetchOutside(node.files);
      const shell = fibonacciShell([node.x, node.y, node.z], 24 + Math.sqrt(found.nodes.length) * 6, found.nodes.length);
      const placed = found.nodes.map((n, i) => ({ ...n, x: shell[i][0], y: shell[i][1], z: shell[i][2] }));
      const holds: GraphEdge[] = placed.filter((n) => n.memberCount !== undefined).map((n) => ({ source: node.id, target: n.id, type: "CONTAINS" }));
      setData((d) => d && { ...mergeInto(d, placed, [...holds, ...found.edges]), outside: d.outside && { ...d.outside, nodes: [...d.outside.nodes.filter((n) => n.id !== node.id), ...placed] } });
      setCameraTarget(computeNodeFocusTarget(node, placed));
    },
    [setData],
  );

  // ---- selection
  const select = useCallback(
    (node: GraphNode, fly = true) => {
      if (node.files) {
        void openFiles(node);
        return;
      }
      setSelectedId(node.id);
      onSelectedNodeChange(node.isCommunity ? null : node.id);
      if (node.isCommunity) {
        setFocusedCommunity(node.id);
        const cur = dataRef.current;
        const nb = new Set<string>([node.id]);
        cur?.edges.forEach((e) => {
          if (e.type === "MEMBER_OF") return;
          if (e.source === node.id) nb.add(e.target);
          if (e.target === node.id) nb.add(e.source);
        });
        setHighlighted(nb);
        if (fly) setCameraTarget(computeNodeFocusTarget(node, []));
        void revealCommunity(node.id);
        return;
      }
      if (fly) setCameraTarget(computeNodeFocusTarget(node, []));
    },
    [onSelectedNodeChange, revealCommunity, openFiles],
  );

  /** The detail panel loaded the connections: highlight the node + the ones on screen, and frame them. */
  const onConnections = useCallback((conns: NodeConnection[]) => {
    const cur = dataRef.current;
    const sel = selectedRef.current;
    if (!cur || !sel) return;
    const ids = new Set([sel, ...conns.map((c) => c.id)]);
    const present = new Set(cur.nodes.filter((n) => ids.has(n.id)).map((n) => n.id));
    if (!impactRef.current?.result && !traceRef.current?.result) setHighlighted(present);
    const node = cur.nodes.find((n) => n.id === sel);
    if (node) setCameraTarget(computeNodeFocusTarget(node, cur.nodes.filter((n) => present.has(n.id) && n.id !== sel)));
  }, []);

  /** Drop a node that is not on screen next to an anchor, then select it. */
  const placeAndSelect = useCallback(
    async (c: NodeConnection, anchorId: string | null) => {
      const cur = dataRef.current;
      if (!cur) return;
      const existing = cur.nodes.find((n) => n.id === c.id);
      if (existing) {
        select(existing);
        return;
      }
      const degrees = await fetchDegrees([c.id]).catch(() => new Map<string, number>());
      const anchor = anchorId ? cur.nodes.find((n) => n.id === anchorId) : undefined;
      const [jx, jy, jz] = seededPoint(c.id, 22);
      const base = connectionNode(c, degrees.get(c.id) ?? 0);
      const node = { ...base, x: (anchor?.x ?? 0) + jx, y: (anchor?.y ?? 0) + jy, z: (anchor?.z ?? 0) + jz };
      const edge: GraphEdge[] = anchor && c.type ? [c.direction === "out" ? { source: anchor.id, target: c.id, type: c.type } : { source: c.id, target: anchor.id, type: c.type }] : [];
      setData((d) => (d ? mergeInto(d, [node], edge) : d));
      select(node);
    },
    [select, setData],
  );

  /** Pull a node in by id (search hit, deep link) when it is not on screen. */
  const placeById = useCallback(
    async (id: string) => {
      const info = await fetchNodeInfo(id).catch(() => null);
      if (!info) return;
      await placeAndSelect({ id, name: info.name, kind: info.kind, file_path: info.file_path, type: "", direction: "in" }, null);
    },
    [placeAndSelect],
  );

  useEffect(() => {
    if (!focusRequest || !dataRef.current) return;
    const n = dataRef.current.nodes.find((x) => x.id === focusRequest.id);
    if (n) select(n);
    else void placeById(focusRequest.id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focusRequest]);

  const navigateToConnection = useCallback((c: NodeConnection) => void placeAndSelect(c, selectedRef.current), [placeAndSelect]);

  /** Double-click: pull in 1-hop neighbours around the node. */
  const expandNeighbors = useCallback(
    async (node: GraphNode) => {
      if (node.files) return openFiles(node);
      const conns = (await fetchNodeConnections(node.id)).filter((c) => c.type !== "MEMBER_OF" && c.type !== "CONTAINS");
      const cur = dataRef.current;
      if (!cur) return;
      const have = new Set(cur.nodes.map((n) => n.id));
      const missing = [...new Map(conns.filter((c) => !have.has(c.id)).map((c) => [c.id, c])).values()].slice(0, EXPAND_LIMIT);
      const degrees = await fetchDegrees(missing.map((c) => c.id)).catch(() => new Map<string, number>());
      const shell = fibonacciShell([node.x, node.y, node.z], 18 + Math.sqrt(missing.length) * 4, missing.length);
      const placed = missing.map((c, i) => ({ ...connectionNode(c, degrees.get(c.id) ?? 0), x: shell[i][0], y: shell[i][1], z: shell[i][2] }));
      const edges: GraphEdge[] = conns.map((c) => (c.direction === "out" ? { source: node.id, target: c.id, type: c.type } : { source: c.id, target: node.id, type: c.type }));
      const shownAfter = new Set([...have, ...placed.map((p) => p.id)]);
      setData((d) => (d ? mergeInto(d, placed, edges.filter((e) => shownAfter.has(e.source) && shownAfter.has(e.target))) : d));
      setSelectedId(node.id);
      setHighlighted(new Set([node.id, ...conns.map((c) => c.id)]));
    },
    [setData, openFiles],
  );

  /** Close the path overlay, and take out the hops it drew that are not graph edges. */
  const dropTrace = useCallback(() => {
    if (!traceRef.current) return;
    setTrace(null);
    setData((d) => (d && d.edges.some((e) => SYNTHETIC_HOPS.has(e.type)) ? { ...d, edges: d.edges.filter((e) => !SYNTHETIC_HOPS.has(e.type)) } : d));
  }, [setData]);

  /** Show (or hide) the selected node's blast radius: the impact tool's tiers, pulled into view on depth shells. */
  const toggleImpact = useCallback(async () => {
    const seed = selectedRef.current;
    if (!seed) return;
    if (impactRef.current?.seed === seed) {
      setImpact(null);
      setHighlighted(null);
      return;
    }
    setDead(null);
    setChanges(null);
    dropTrace();
    setImpact({ seed, result: null, loading: true, error: null });
    try {
      const result = await fetchImpact(seed);
      if (selectedRef.current !== seed) return;
      const cur = dataRef.current;
      if (!cur) return;
      const anchor = cur.nodes.find((n) => n.id === seed);
      const center: [number, number, number] = anchor ? [anchor.x, anchor.y, anchor.z] : [0, 0, 0];
      const have = new Set(cur.nodes.map((n) => n.id));
      const missing = result.affected.filter((s) => !have.has(s.id)).slice(0, IMPACT_PULL_LIMIT);
      const missingCallees = result.callees.filter((c) => !have.has(c.id)).slice(0, 20);
      const degrees = await fetchDegrees([...missing, ...missingCallees].map((s) => s.id)).catch(() => new Map<string, number>());
      const byDepth = new Map<number, ImpactSymbol[]>();
      for (const s of missing) byDepth.set(s.depth, [...(byDepth.get(s.depth) ?? []), s]);
      const placed: GraphNode[] = [];
      for (const [depth, list] of byDepth) {
        const shell = fibonacciShell(center, 24 * depth + 4 * Math.sqrt(list.length), list.length);
        list.forEach((s, i) => placed.push({ ...connectionNode({ ...s, type: s.via, direction: "in", file_path: s.file_path }, degrees.get(s.id) ?? 0), x: shell[i][0], y: shell[i][1], z: shell[i][2] }));
      }
      const inner = fibonacciShell(center, 12, missingCallees.length);
      missingCallees.forEach((c, i) => placed.push({ ...connectionNode({ ...c, type: "CALLS", direction: "out", file_path: c.file_path }, degrees.get(c.id) ?? 0), x: inner[i][0], y: inner[i][1], z: inner[i][2] }));
      const shownAfter = new Set([...have, ...placed.map((n) => n.id)]);
      const edges = await fetchEdgesTouching([seed, ...placed.map((n) => n.id)], shownAfter).catch(() => [] as GraphEdge[]);
      if (selectedRef.current !== seed) return;
      setData((d) => (d ? mergeInto(d, placed, edges) : d));
      const blast = new Set([seed, ...result.affected.map((s) => s.id), ...result.callees.map((c) => c.id)]);
      setHighlighted(blast);
      setImpact({ seed, result, loading: false, error: null });
      setCameraTarget(computeCameraTarget([...cur.nodes, ...placed], blast));
    } catch (e) {
      setImpact({ seed, result: null, loading: false, error: e instanceof Error ? e.message : String(e) });
    }
  }, [setData, dropTrace]);

  // The view's community, or "" for the galaxy. Overlays key on this, not on `view`, which also changes on every
  // ?node= selection: reloading an overlay per click would re-run its queries for nothing.
  const viewCommunity = view.kind === "galaxy" ? "" : view.communityId;

  /** Pull the given ids into the open community's view, placed by the layout next to what they touch. */
  const pullIn = useCallback(
    async (items: { id: string; name: string; kind: string; file_path: string; start_line: number | null }[], extraEdges: GraphEdge[] = []): Promise<GraphNode[]> => {
      const cur = dataRef.current;
      if (!cur || (!items.length && !extraEdges.length)) return [];
      const have = new Set(cur.nodes.map((n) => n.id));
      const missing = [...new Map(items.filter((m) => !have.has(m.id)).map((m) => [m.id, m])).values()];
      const degrees = missing.length ? await fetchDegrees(missing.map((m) => m.id)).catch(() => new Map<string, number>()) : new Map<string, number>();
      const fresh = missing.map((m) => connectionNode({ ...m, type: "", direction: "in" }, degrees.get(m.id) ?? 0));
      const shown = new Set([...have, ...fresh.map((n) => n.id)]);
      const fetched = fresh.length ? await fetchEdgesTouching(fresh.map((n) => n.id), shown).catch(() => [] as GraphEdge[]) : [];
      const edges = [...fetched, ...extraEdges.filter((e) => shown.has(e.source) && shown.has(e.target))];
      const placed = extendLayout((dataRef.current ?? cur).nodes, fresh, edges);
      setData((d) => (d ? mergeInto(d, placed, edges) : d));
      return placed;
    },
    [setData],
  );

  /** Dead-code overlay: tint the stars by dead share (galaxy) or the dead members (community), pulling those in. */
  const loadDead = useCallback(async () => {
    setImpact(null);
    setChanges(null);
    dropTrace();
    setHighlighted(null);
    setDead({ counts: null, members: null, loading: true, error: null });
    try {
      const flagged = await fetchDead();
      if (!viewCommunity) {
        const { counts, others } = deadByStar(flagged, new Set((await fetchCommunities()).map((c) => c.id)));
        setDead((d) => d && { ...d, counts, members: others, loading: false });
        return;
      }
      const members = flagged.filter((m) => m.communityId === viewCommunity);
      const have = new Set(dataRef.current?.nodes.map((n) => n.id));
      await pullIn(members.filter((m) => !have.has(m.id)).slice(0, DEAD_PULL_LIMIT));
      setDead((d) => d && { ...d, members, loading: false });
    } catch (e) {
      setDead((d) => d && { ...d, loading: false, error: e instanceof Error ? e.message : String(e) });
    }
  }, [viewCommunity, pullIn, dropTrace]);

  const toggleDead = useCallback(() => {
    if (deadRef.current) setDead(null);
    else void loadDead();
  }, [loadDead]);

  /**
   * Changes overlay: what a diff changes (white) and what it may break (the diff_impact tool's tiers). Stars take
   * the colour of their most severe member, white when a member changed; a community view pulls its own in.
   */
  const loadChanges = useCallback(
    async (ref: string) => {
      setImpact(null);
      setDead(null);
      dropTrace();
      setHighlighted(null);
      setChanges({ ref, result: null, communityOf: null, loading: true, error: null });
      try {
        const result = await fetchChanges(ref);
        const ids = [...new Set([...result.changed.map((c) => c.id), ...result.affected.map((a) => a.id)])];
        const communityOf = await fetchCommunitiesOf(ids);
        if (viewCommunity) {
          const mine = [...result.changed, ...result.affected].filter((x) => communityOf.get(x.id) === viewCommunity);
          await pullIn(mine.slice(0, CHANGES_PULL_LIMIT));
        }
        setChanges((c) => (c && c.ref === ref ? { ...c, result, communityOf, loading: false } : c));
      } catch (e) {
        setChanges((c) => (c && c.ref === ref ? { ...c, loading: false, error: e instanceof Error ? e.message : String(e) } : c));
      }
    },
    [viewCommunity, pullIn, dropTrace],
  );

  const toggleChanges = useCallback(() => {
    if (changesRef.current) setChanges(null);
    else void loadChanges("");
  }, [loadChanges]);

  /**
   * Path overlay ("show path A→B"): the trace tool's ranked paths between two symbols. Its steps are pulled into
   * the view and joined by their hops; in the galaxy each step sits by its community's star, so the path reads as
   * the communities it crosses.
   */
  const drawPath = useCallback(
    async (path: TracePath | null, communityOf: Map<string, string> | null) => {
      const cur = dataRef.current;
      if (!cur || !path) return;
      const steps = path.steps;
      const hops = pathHops(path);
      let placed: GraphNode[];
      if (viewCommunity) {
        placed = await pullIn(steps.map((s) => ({ id: s.id, name: s.name, kind: s.kind, file_path: s.file, start_line: s.line })), hops);
      } else {
        const have = new Map(cur.nodes.map((n) => [n.id, n]));
        const missing = steps.filter((s) => !have.has(s.id));
        const degrees = missing.length ? await fetchDegrees(missing.map((s) => s.id)).catch(() => new Map<string, number>()) : new Map<string, number>();
        placed = [];
        let prev: [number, number, number] = [0, 0, 0];
        for (const s of steps) {
          const there = have.get(s.id);
          if (there) {
            prev = [there.x, there.y, there.z];
            continue;
          }
          const star = have.get(communityOf?.get(s.id) ?? "");
          const [jx, jy, jz] = seededPoint(s.id, star ? star.size * 1.8 + 12 : 16);
          const base: [number, number, number] = star ? [star.x, star.y, star.z] : prev;
          const n = connectionNode({ id: s.id, name: s.name, kind: s.kind, file_path: s.file, type: "", direction: "in" }, degrees.get(s.id) ?? 0);
          const node = { ...n, x: base[0] + jx, y: base[1] + jy, z: base[2] + jz, size: n.size * 0.7 };
          placed.push(node);
          prev = [node.x, node.y, node.z];
        }
        setData((d) => (d ? mergeInto(d, placed, hops) : d));
      }
      const ids = new Set(steps.map((s) => s.id));
      setCameraTarget(computeCameraTarget([...cur.nodes, ...placed], ids));
    },
    [viewCommunity, pullIn, setData],
  );

  const runTrace = useCallback(
    async (source: TraceEnd, target: TraceEnd, allEdges: boolean, keepSelection = false) => {
      setImpact(null);
      setDead(null);
      setChanges(null);
      setHighlighted(null);
      // The panel takes the right column; a step's detail opens again from it. A path reopened after a drill keeps
      // the view's selection (the node the drill was for).
      if (!keepSelection) {
        setSelectedId(null);
        onSelectedNodeChange(null);
      }
      setTrace({ source, target, allEdges, result: null, shown: 0, communityOf: null, loading: true, error: null });
      const current = (t: TraceState | null) => !!t && t.source.id === source.id && t.target?.id === target.id && t.allEdges === allEdges;
      try {
        const result = await fetchTrace(source.id, target.id, allEdges);
        const shown = firstShown(result);
        const steps = [...result.paths, ...(result.reverse ? [result.reverse] : [])].flatMap((p) => p.steps.map((s) => s.id));
        const communityOf = await fetchCommunitiesOf([...new Set(steps)]).catch(() => new Map<string, string>());
        if (!current(traceRef.current)) return;
        setTrace((t) => (current(t) ? { ...t!, result, shown, communityOf, loading: false } : t));
        await drawPath(pickPath(result, shown), communityOf);
      } catch (e) {
        setTrace((t) => (current(t) ? { ...t!, loading: false, error: e instanceof Error ? e.message : String(e) } : t));
      }
    },
    [drawPath, onSelectedNodeChange],
  );

  const nameOf = useCallback((id: string) => dataRef.current?.nodes.find((n) => n.id === id)?.name ?? nameFromId(id), []);

  /** `p` / the detail panel's path button: start a path at the selection, or end the one being picked there. */
  const pathKey = useCallback(() => {
    const sel = selectedRef.current;
    if (!sel || sel.endsWith(":Community")) return;
    const t = traceRef.current;
    if (t && !t.target) {
      if (t.source.id === sel) setTrace(null);
      else void runTrace(t.source, { id: sel, name: nameOf(sel) }, t.allEdges);
      return;
    }
    dropTrace();
    setTrace({ source: { id: sel, name: nameOf(sel) }, target: null, allEdges: t?.allEdges ?? false, result: null, shown: 0, communityOf: null, loading: false, error: null });
  }, [runTrace, dropTrace, nameOf]);

  const showPath = useCallback(
    (index: number) => {
      const t = traceRef.current;
      if (!t?.result) return;
      setTrace({ ...t, shown: index });
      void drawPath(pickPath(t.result, index), t.communityOf);
    },
    [drawPath],
  );

  // An overlay open when the view changed opens again for this view (galaxy counts mean nothing inside a community,
  // so it reloads rather than carrying data over), once this view's data is in: pulling members in needs it. A
  // path being picked keeps its start, so the end can be found by a search that jumps to another community.
  const openOverlay = useCallback(
    (o: Overlay) => {
      if (o?.kind === "dead") return void loadDead();
      if (o?.kind === "changes") return void loadChanges(o.ref);
      if (o?.target) return void runTrace(o.source, o.target, o.allEdges, true);
      setDead(null);
      setChanges(null);
      dropTrace();
      if (o) setTrace({ source: o.source, target: null, allEdges: o.allEdges, result: null, shown: 0, communityOf: null, loading: false, error: null });
    },
    [loadDead, loadChanges, runTrace, dropTrace],
  );

  useEffect(() => {
    const o = carried.current;
    if (!data || !o) return;
    carried.current = null;
    openOverlay(o);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data]);

  // An overlay from the URL for this same view: open it now, or once the view's data is in (as a carried one).
  useEffect(() => {
    const o = overlay ?? null;
    const key = overlayKey(o);
    if (key === ownKey.current) return;
    ownKey.current = key;
    if (dataRef.current) openOverlay(o);
    else carried.current = o;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [overlay]);

  // Tell App which overlay is open, so the next view opens it too. Not before the carried one has opened: that
  // would report "none" and lose it.
  useEffect(() => {
    if (carried.current) return;
    const o: Overlay = dead
      ? { kind: "dead" }
      : changes
        ? { kind: "changes", ref: changes.ref }
        : trace
          ? { kind: "path", source: trace.source, target: trace.target, allEdges: trace.allEdges }
          : null;
    ownKey.current = overlayKey(o);
    onOverlayChange?.(o);
  }, [dead, changes, trace, onOverlayChange]);

  // In the galaxy the stars a path crosses light up too; inside a community only its steps do.
  const traceTint = useMemo(() => {
    const path = shownPath(trace);
    return path ? pathTint(path, mode === "galaxy" ? (trace?.communityOf ?? null) : null) : null;
  }, [trace, mode]);

  const traceLit = useMemo(() => (traceTint ? new Set(traceTint.keys()) : null), [traceTint]);

  const traceEdges = useMemo(() => {
    const path = shownPath(trace);
    return path ? pathEdgeKeys(path) : null;
  }, [trace]);

  const changesTint = useMemo(() => {
    const r = changes?.result;
    if (!r) return null;
    const m = new Map<string, string>();
    const worst = new Map<string, number>();
    const touched = new Set<string>();
    for (const a of r.affected) {
      if (a.changed) continue;
      m.set(a.id, IMPACT_COLORS[a.tier]);
      const cid = changes.communityOf?.get(a.id);
      if (cid) worst.set(cid, Math.max(worst.get(cid) ?? 0, TIER_RANK[a.tier]));
    }
    for (const c of r.changed) {
      m.set(c.id, IMPACT_COLORS.seed);
      const cid = changes.communityOf?.get(c.id);
      if (cid) touched.add(cid);
    }
    const byRank = ["", "MAY NEED TESTING", "LIKELY AFFECTED", "WILL BREAK"] as const;
    for (const [cid, rank] of worst) m.set(cid, IMPACT_COLORS[byRank[rank] as keyof typeof TIER_RANK]);
    touched.forEach((cid) => m.set(cid, IMPACT_COLORS.seed));
    return m;
  }, [changes]);

  const deadTint = useMemo(() => {
    if (!dead) return null;
    const m = new Map<string, string>();
    if (dead.counts) {
      const sizes = new Map(communities.map((c) => [c.id, c.memberCount]));
      for (const c of dead.counts) {
        const flagged = c.dead + c.possibly;
        if (flagged > 0 && sizes.has(c.id)) m.set(c.id, deadShareColor(flagged / Math.max(1, sizes.get(c.id)!)));
      }
    }
    dead.members?.forEach((d) => m.set(d.id, d.status === "dead" ? DEAD_COLORS.dead : DEAD_COLORS.possibly));
    return m;
  }, [dead, communities]);

  const impactTint = useMemo(() => {
    const r = impact?.result;
    if (!r) return null;
    const m = new Map<string, string>();
    r.callees.forEach((c) => m.set(c.id, IMPACT_COLORS.callee));
    r.affected.forEach((s) => m.set(s.id, IMPACT_COLORS[s.tier]));
    m.set(r.symbol_id, IMPACT_COLORS.seed);
    return m;
  }, [impact]);
  const tinted = impactTint ?? traceTint ?? changesTint ?? deadTint;

  // Brighten the edges inside a blast radius (one symbol's or a diff's): they are the paths the break travels.
  const radius = impactTint ?? changesTint;
  const emphasisedEdges = useMemo(() => {
    if (traceEdges) return traceEdges;
    if (!radius || !data) return null;
    return new Set(data.edges.filter((e) => radius.has(e.source) && radius.has(e.target)).map((e) => `${e.source}|${e.target}`));
  }, [radius, data, traceEdges]);

  const focusId = useCallback(
    (id: string) => {
      const n = dataRef.current?.nodes.find((x) => x.id === id);
      if (n) select(n);
      else void placeById(id);
    },
    [select, placeById],
  );

  const clearSelection = useCallback(() => {
    setImpact(null);
    setSelectedId(null);
    setHighlighted(null);
    setFocusedCommunity(null);
    onSelectedNodeChange(null);
  }, [onSelectedNodeChange]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement) return;
      // Esc clears the selection first; with nothing selected it closes the path.
      if (e.key === "Escape") {
        if (!selectedRef.current && traceRef.current) dropTrace();
        else clearSelection();
      }
      if (e.key === "p" && !e.metaKey && !e.ctrlKey) pathKey();
      if (e.key === "d" && !e.metaKey && !e.ctrlKey) toggleDead();
      if (e.key === "c" && !e.metaKey && !e.ctrlKey) toggleChanges();
      if (e.key === "i" && !e.metaKey && !e.ctrlKey && selectedRef.current && !selectedRef.current.endsWith(":Community")) void toggleImpact();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [clearSelection, toggleImpact, toggleDead, toggleChanges, pathKey, dropTrace]);

  // ---- filtering
  const labelCounts = useMemo(() => {
    const m = new Map<string, number>();
    data?.nodes.forEach((n) => !n.isCommunity && m.set(n.label, (m.get(n.label) ?? 0) + 1));
    return [...m.entries()].sort((a, b) => b[1] - a[1]);
  }, [data]);
  const edgeCounts = useMemo(() => {
    const m = new Map<string, number>();
    data?.edges.forEach((e) => m.set(e.type, (m.get(e.type) ?? 0) + 1));
    return [...m.entries()].sort((a, b) => b[1] - a[1]);
  }, [data]);
  const filteredData = useMemo<GraphData | null>(() => {
    if (!data) return null;
    if (!disabledLabels.size && !disabledEdges.size) return data;
    const nodes = data.nodes.filter((n) => n.isCommunity || !disabledLabels.has(n.label));
    const ids = new Set(nodes.map((n) => n.id));
    return { ...data, nodes, edges: data.edges.filter((e) => !disabledEdges.has(e.type) && ids.has(e.source) && ids.has(e.target)) };
  }, [data, disabledLabels, disabledEdges]);
  const toggle = (set: Set<string>, v: string) => {
    const next = new Set(set);
    if (next.has(v)) next.delete(v);
    else next.add(v);
    return next;
  };

  const stars = useMemo(() => (mode === "galaxy" ? (data?.nodes.filter((n) => n.isCommunity) ?? []) : []), [data, mode]);
  const lod = useMemo(
    () => (mode === "galaxy" ? { stars, revealed, callbacks: { onReveal: (id: string) => void revealCommunity(id), onUnload: unloadCommunity } } : null),
    [mode, stars, revealed, revealCommunity, unloadCommunity],
  );

  const focused = focusedCommunity ? communities.find((c) => c.id === focusedCommunity) : undefined;
  const selectedNode = selectedId ? data?.nodes.find((n) => n.id === selectedId) : undefined;
  const showDetail = selectedId && !selectedNode?.isCommunity;
  const showTrace = !!trace?.target && !showDetail;
  const showChanges = !!changes && !showDetail && !showTrace;
  const showDead = !!dead && !showDetail && !showTrace;
  const rightOpen = !!(showDetail || showTrace || showChanges || showDead || focused);
  const shownNodes = filteredData?.nodes.length ?? 0;

  return (
    <div className="relative h-full w-full">
      <div className="absolute inset-0">
        {filteredData && (
          <ErrorBoundary onRetry={reload}>
            <GraphScene
              data={filteredData}
              highlighted={highlighted ?? traceLit}
              tinted={tinted}
              emphasisedEdges={emphasisedEdges}
              selectedId={selectedId}
              hovered={hovered}
              showLabels={showLabels}
              cameraTarget={cameraTarget}
              lod={lod}
              onHover={setHovered}
              onSelect={(n) => select(n)}
              onDoubleSelect={(n) => (n.isCommunity ? onDrill(n.id, n.name) : void expandNeighbors(n))}
              onBackground={clearSelection}
            />
          </ErrorBoundary>
        )}
        <div className="vignette absolute inset-0" />
        <div className="scene-glow absolute inset-0" />
      </div>

      {/* left panel */}
      <div className="glass animate-fade-in absolute top-3 bottom-3 left-3 flex flex-col overflow-hidden rounded-xl" style={{ width: LEFT_W }}>
        {mode === "galaxy" ? (
          <GalaxyNav
            communities={communities}
            outside={data?.outside?.nodes ?? []}
            focusedId={focusedCommunity ?? selectedId}
            onFocus={(id) => {
              const n = dataRef.current?.nodes.find((x) => x.id === id);
              if (n) select(n);
            }}
            onDrill={(id, name) => onDrill(id, name)}
          />
        ) : (
          <>
            <FilterPanel
              labelCounts={labelCounts}
              edgeCounts={edgeCounts}
              enabledLabels={new Set(labelCounts.map(([l]) => l).filter((l) => !disabledLabels.has(l)))}
              enabledEdgeTypes={new Set(edgeCounts.map(([t]) => t).filter((t) => !disabledEdges.has(t)))}
              showLabels={showLabels}
              onToggleLabel={(l) => setDisabledLabels((s) => toggle(s, l))}
              onToggleEdgeType={(t) => setDisabledEdges((s) => toggle(s, t))}
              onShowLabels={setShowLabels}
            />
            <div className="mx-3 border-t" />
            <div className="min-h-0 flex-1">
              <Sidebar
                nodes={filteredData?.nodes ?? []}
                selectedId={selectedId}
                onSelect={(n) => select(n)}
                onHighlightDir={(ids) => {
                  setHighlighted(ids);
                  if (ids && dataRef.current) setCameraTarget(computeCameraTarget(dataRef.current.nodes, ids));
                }}
              />
            </div>
          </>
        )}
      </div>

      {/* HUD */}
      <div className="pointer-events-none absolute top-3 flex justify-center" style={{ left: LEFT_W + 24, right: (rightOpen ? RIGHT_W : 0) + 24 }}>
        <div className="glass-soft pointer-events-auto flex items-center gap-3 rounded-full px-4 py-1.5 text-[11.5px] text-muted-foreground" data-testid="hud">
          {mode === "galaxy" ? (
            <span>
              <span className="font-mono text-foreground">{formatCount(stars.length)}</span> communities
              {!!data?.outside?.count && <> · <span className="font-mono text-foreground">{formatCount(data.outside.count)}</span> definitions outside</>}
              {revealed.size > 0 && <> · <span className="font-mono text-foreground">{formatCount([...membersByCommunity.current.values()].flat().length)}</span> members bloomed</>}
            </span>
          ) : (
            <span>
              <span className="font-mono text-foreground">{formatCount(loadedMembers)}</span> of <span className="font-mono text-foreground">{formatCount(totalCount)}</span> members
              {shownNodes > loadedMembers && <> (+{shownNodes - loadedMembers} linked)</>}
            </span>
          )}
          {totals && (
            <span className="hidden xl:inline">
              graph <span className="font-mono">{formatCount(totals.nodes)}</span> nodes · <span className="font-mono">{formatCount(totals.edges)}</span> edges
            </span>
          )}
          {streaming && <Loader2 className="size-3.5 animate-spin" />}
          {mode === "community" && !streaming && loadedMembers < totalCount && (
            <button className="rounded-full bg-white/8 px-2 py-0.5 text-foreground hover:bg-white/14" onClick={loadMore}>
              Load {Math.min(REVEAL_MEMBER_LIMIT, totalCount - loadedMembers)} more
            </button>
          )}
          {trace && !trace.target && (
            <span className="flex items-center gap-1 rounded-full bg-white/8 px-2 py-0.5 text-foreground" data-testid="path-picking">
              <Route className="size-3" style={{ color: PATH_COLORS.source }} /> from <span className="max-w-40 truncate font-mono">{trace.source.name}</span>: select the end, press p
              <button className="ml-0.5 text-muted-foreground hover:text-foreground" onClick={() => setTrace(null)} title="Cancel">
                <X className="size-3" />
              </button>
            </span>
          )}
          <button
            className={cn("flex items-center gap-1 rounded-full px-2 py-0.5", changes ? "bg-sky-400/15 text-sky-100" : "hover:text-foreground")}
            onClick={toggleChanges}
            title="Changes overlay: a diff and its blast radius (c)"
            data-testid="changes-toggle"
          >
            <GitCompareArrows className="size-3" /> Changes
          </button>
          <button
            className={cn("flex items-center gap-1 rounded-full px-2 py-0.5", dead ? "bg-red-500/15 text-red-200" : "hover:text-foreground")}
            onClick={toggleDead}
            title="Dead-code overlay (d)"
            data-testid="dead-toggle"
          >
            <Skull className="size-3" /> Dead code
          </button>
          {(highlighted || selectedId) && (
            <button className="flex items-center gap-1 hover:text-foreground" onClick={clearSelection}>
              <X className="size-3" /> Clear
            </button>
          )}
          <button className="hover:text-foreground" onClick={reload} title="Refresh">
            <RefreshCw className="size-3" />
          </button>
        </div>
      </div>

      {/* right panel */}
      {showDetail && selectedId && (
        <div className="absolute top-3 right-3 bottom-3" style={{ width: RIGHT_W }}>
          <NodeDetailPanel
            key={selectedId}
            nodeId={selectedId}
            onClose={clearSelection}
            onNavigate={navigateToConnection}
            onConnections={onConnections}
            impact={
              <>
                <ImpactSection
                  result={impact?.seed === selectedId ? impact.result : null}
                  loading={impact?.seed === selectedId && impact.loading}
                  error={impact?.seed === selectedId ? impact.error : null}
                  active={impact?.seed === selectedId && !!impact.result}
                  onToggle={() => void toggleImpact()}
                  onNavigate={focusId}
                />
                <PathSection
                  selected={{ id: selectedId, name: nameOf(selectedId) }}
                  pick={trace}
                  onStart={pathKey}
                  onTo={pathKey}
                  onCancel={() => setTrace(null)}
                />
              </>
            }
            onOpenCommunity={(id, name) => {
              if (view.kind === "community" && id === view.communityId) return;
              onDrill(id, name);
            }}
          />
        </div>
      )}
      {showTrace && trace?.target && (
        <div className="absolute top-3 right-3 bottom-3" style={{ width: RIGHT_W }}>
          <TracePanel
            source={trace.source}
            target={trace.target}
            result={trace.result}
            shown={trace.shown}
            allEdges={trace.allEdges}
            loading={trace.loading}
            error={trace.error}
            onShow={showPath}
            onAllEdges={(all) => void runTrace(trace.source, trace.target!, all)}
            onSwap={() => void runTrace(trace.target!, trace.source, trace.allEdges)}
            onClose={dropTrace}
            onSelect={focusId}
          />
        </div>
      )}
      {showChanges && changes && (
        <div className="absolute top-3 right-3 bottom-3" style={{ width: RIGHT_W }}>
          <ChangesPanel
            mode={mode}
            refText={changes.ref}
            result={changes.result}
            communityOf={changes.communityOf}
            communities={communities}
            communityId={viewCommunity}
            loading={changes.loading}
            error={changes.error}
            onRef={(ref) => void loadChanges(ref)}
            onClose={() => setChanges(null)}
            onFocusCommunity={(id) => {
              const n = dataRef.current?.nodes.find((x) => x.id === id);
              if (n) select(n);
            }}
            onSelect={focusId}
          />
        </div>
      )}
      {showDead && dead && (
        <div className="absolute top-3 right-3 bottom-3" style={{ width: RIGHT_W }}>
          <DeadCodePanel
            mode={mode}
            counts={dead.counts}
            communities={communities}
            members={dead.members}
            loading={dead.loading}
            error={dead.error}
            onClose={() => setDead(null)}
            onFocusCommunity={(id) => {
              const n = dataRef.current?.nodes.find((x) => x.id === id);
              if (n) select(n);
            }}
            onSelect={focusId}
          />
        </div>
      )}
      {!showDetail && !showTrace && !showDead && !showChanges && focused && mode === "galaxy" && (
        <div className="glass animate-fade-in absolute top-3 right-3 overflow-hidden rounded-xl" style={{ width: RIGHT_W }} data-testid="community-card">
          <div className="border-b px-4 pt-3.5 pb-3">
            <div className="flex items-start gap-2">
              <span className="mt-1.5 size-2.5 shrink-0 rounded-full" style={{ background: getRepoColor(focused.region), boxShadow: `0 0 8px ${getRepoColor(focused.region)}` }} />
              <div className="min-w-0 flex-1">
                <div className="text-[13.5px] leading-snug font-medium">{focused.name}</div>
                <div className="mt-0.5 text-[11px] text-muted-foreground">
                  <span className="font-mono text-foreground">{formatCount(focused.memberCount)}</span> members · {focused.region}
                </div>
              </div>
              <button className="rounded p-1 text-muted-foreground hover:bg-white/8 hover:text-foreground" onClick={clearSelection}>
                <X className="size-4" />
              </button>
            </div>
          </div>
          <div className="space-y-3 px-4 py-3 text-xs">
            {focused.topSymbols.length > 0 && (
              <div>
                <div className="mb-1 text-[10.5px] font-semibold tracking-wide text-muted-foreground uppercase">Top symbols</div>
                <div className="flex flex-wrap gap-1">
                  {focused.topSymbols.map((s) => (
                    <span key={s} className="rounded-md bg-white/6 px-1.5 py-0.5 font-mono text-[11px]">{s}</span>
                  ))}
                </div>
              </div>
            )}
            {focused.directories.length > 0 && (
              <div>
                <div className="mb-1 text-[10.5px] font-semibold tracking-wide text-muted-foreground uppercase">Directories</div>
                {focused.directories.map((d) => (
                  <div key={d} className="truncate font-mono text-[11px] text-muted-foreground">{d}</div>
                ))}
              </div>
            )}
            <button
              className="flex w-full items-center justify-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:bg-primary/90"
              onClick={() => onDrill(focused.id, focused.name)}
            >
              Drill into community <ArrowRight className="size-3.5" />
            </button>
          </div>
        </div>
      )}

      {/* bottom: legend + hint */}
      <div className="pointer-events-none absolute bottom-3 flex flex-col items-center gap-2" style={{ left: LEFT_W + 24, right: (rightOpen ? RIGHT_W : 0) + 24 }}>
        <div className="text-[11px] text-muted-foreground/80">
          {mode === "galaxy"
            ? stars.length
              ? "Click a star to focus · double-click to drill in · fly close to bloom its members"
              : "Click a node for callers & callees · double-click to pull in neighbours · Esc clears"
            : "Click a node for callers & callees · double-click to pull in neighbours · Esc clears"}
        </div>
        <Legend mode={mode} overlay={impact?.result ? "impact" : traceTint ? "path" : changes?.result ? "changes" : dead ? "dead" : null} />
      </div>

      {/* loading / error / empty */}
      {loading && (
        <div className="absolute inset-0 flex items-center justify-center">
          <div className="glass-soft flex items-center gap-2 rounded-full px-4 py-2 text-xs text-muted-foreground">
            <Loader2 className="size-4 animate-spin" /> {mode === "galaxy" ? "Mapping the galaxy…" : "Loading community…"}
          </div>
        </div>
      )}
      {error && !loading && (
        <div className="absolute inset-0 flex items-center justify-center">
          <div className="glass max-w-md rounded-xl p-5 text-sm">
            <div className="font-medium">Could not load the graph</div>
            <div className="mt-1 font-mono text-xs break-words text-muted-foreground">{error}</div>
            <button className="mt-4 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground" onClick={reload}>
              Retry
            </button>
          </div>
        </div>
      )}
      {!loading && !error && data && data.nodes.length === 0 && (
        <div className={cn("absolute inset-0 flex items-center justify-center text-sm text-muted-foreground")}>
          {mode === "community" ? (
            "This community has no members."
          ) : (
            <div className="glass max-w-md rounded-xl p-5" data-testid="empty">
              <div className="font-medium text-foreground">This graph holds no function and no class</div>
              {data.lookedAt && whyEmpty(data.lookedAt).map((line) => <p key={line} className="mt-2">{line}</p>)}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

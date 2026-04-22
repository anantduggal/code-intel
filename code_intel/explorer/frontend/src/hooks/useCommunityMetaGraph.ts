// Hook that builds a graphology Graph of significant communities as meta-nodes
// with inter-community edges weighted by cross-community call/import counts.
// Falls back to mock data when MCP server is unavailable.

import { useEffect, useState } from "react";
import Graph from "graphology";
import circular from "graphology-layout/circular";
import { callTool } from "../mcp-client";
import type { CommunityMetaNode } from "../types";
import { getMetaNodeColor } from "../utils/colors";

// ---------------------------------------------------------------------------
// Return type
// ---------------------------------------------------------------------------

interface UseCommunityMetaGraph {
  graph: Graph | null;
  communities: CommunityMetaNode[];
  loading: boolean;
  error: string | null;
}

// ---------------------------------------------------------------------------
// Cypher response parser (same pattern as CommunityOverview.tsx)
// ---------------------------------------------------------------------------

function parseCypherRows(raw: unknown): Record<string, unknown>[] {
  if (!raw || typeof raw !== "object") return [];
  const result = raw as Record<string, unknown>;
  if (Array.isArray(result.content)) {
    for (const item of result.content) {
      if (
        typeof item === "object" &&
        item !== null &&
        "text" in item &&
        typeof (item as Record<string, string>).text === "string"
      ) {
        try {
          const parsed = JSON.parse((item as Record<string, string>).text);
          if (Array.isArray(parsed)) {
            return parsed as Record<string, unknown>[];
          }
        } catch {
          // Not valid JSON -- skip
        }
      }
    }
  }
  return [];
}

// ---------------------------------------------------------------------------
// Metadata parser (community metadata is stored as JSON string in KuzuDB)
// ---------------------------------------------------------------------------

interface RawMetadata {
  member_count?: number;
  intent?: string;
  top_symbols?: string[];
  directories?: string[];
}

function parseMetadata(raw: unknown): RawMetadata {
  if (!raw) return {};
  if (typeof raw === "string") {
    try {
      return JSON.parse(raw) as RawMetadata;
    } catch {
      return {};
    }
  }
  return raw as RawMetadata;
}

// ---------------------------------------------------------------------------
// Mock fallback: 7 communities matching useCommunities.ts MOCK_COMMUNITIES
// ---------------------------------------------------------------------------

const MOCK_COMMUNITIES: CommunityMetaNode[] = [
  { id: "community:0:Community", name: "API Handlers", memberCount: 47, intent: "HTTP request handling and validation", topSymbols: ["handle_request", "validate_input", "send_response"], directories: ["example/services/api/", "app/api/"] },
  { id: "community:1:Community", name: "Invoice Pipeline", memberCount: 63, intent: "Invoice processing and encoding pipeline", topSymbols: ["process_invoice", "encode_frame", "merge_audio"], directories: ["example/services/invoice/", "lib/media_pipeline/"] },
  { id: "community:2:Community", name: "Database Layer", memberCount: 91, intent: "Database access objects and session management", topSymbols: ["SessionDAO", "query_builder", "migrate_schema"], directories: ["db/depot/", "core/db/"] },
  { id: "community:3:Community", name: "Authentication", memberCount: 32, intent: "User authentication and authorization", topSymbols: ["verify_token", "create_session", "check_permissions"], directories: ["example/services/auth/", "core/auth/"] },
  { id: "community:4:Community", name: "Widget Engine", memberCount: 55, intent: "Widget generation and facial rendering", topSymbols: ["generate_widget", "render_face", "apply_expression"], directories: ["example/services/widget/", "lib/image_rendering/"] },
  { id: "community:5:Community", name: "Temporal Workflows", memberCount: 78, intent: "Distributed workflow orchestration with Temporal", topSymbols: ["InvoiceWorkflow", "TranslationActivity", "retry_policy"], directories: ["example/temporal/workflows/", "example/temporal/activities/"] },
  { id: "community:6:Community", name: "Storage & Cache", memberCount: 28, intent: "S3 storage operations and Redis caching layer", topSymbols: ["upload_to_s3", "get_cached", "invalidate_cache"], directories: ["core/storage/", "core/cache/"] },
];

const MOCK_INTER_EDGES: Array<{ source: string; target: string; weight: number }> = [
  { source: "community:0:Community", target: "community:3:Community", weight: 15 },
  { source: "community:0:Community", target: "community:2:Community", weight: 12 },
  { source: "community:1:Community", target: "community:2:Community", weight: 8 },
  { source: "community:5:Community", target: "community:1:Community", weight: 10 },
  { source: "community:5:Community", target: "community:3:Community", weight: 6 },
  { source: "community:4:Community", target: "community:1:Community", weight: 7 },
  { source: "community:6:Community", target: "community:2:Community", weight: 9 },
];

// ---------------------------------------------------------------------------
// Graph builder (shared between live and mock paths)
// ---------------------------------------------------------------------------

function buildMetaGraph(
  communities: CommunityMetaNode[],
  interEdges: Array<{ source: string; target: string; weight: number }>,
): Graph {
  const graph = new Graph();

  for (let i = 0; i < communities.length; i++) {
    const c = communities[i];
    graph.addNode(c.id, {
      label: c.name,
      size: Math.max(10, Math.min(50, Math.sqrt(c.memberCount) * 3)),
      color: getMetaNodeColor(c.id),
      x: 0,
      y: 0,
      memberCount: c.memberCount,
      intent: c.intent,
      topSymbols: c.topSymbols,
    });
  }

  for (const edge of interEdges) {
    if (graph.hasNode(edge.source) && graph.hasNode(edge.target)) {
      const key = `${edge.source}->${edge.target}`;
      if (!graph.hasEdge(key)) {
        graph.addEdgeWithKey(key, edge.source, edge.target, {
          size: Math.max(1, Math.min(5, Math.log(edge.weight + 1))),
          type: "arrow",
        });
      }
    }
  }

  circular.assign(graph);
  return graph;
}

// ---------------------------------------------------------------------------
// Minimum member count to be a "significant" community
// ---------------------------------------------------------------------------

const MIN_MEMBER_COUNT = 10;

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

export function useCommunityMetaGraph(): UseCommunityMetaGraph {
  const [graph, setGraph] = useState<Graph | null>(null);
  const [communities, setCommunities] = useState<CommunityMetaNode[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;

    async function fetchMetaGraph() {
      setLoading(true);
      setError(null);

      try {
        // Step 1: Fetch all communities
        const communityResult = await callTool("cypher", {
          query: "MATCH (c:CodeNode) WHERE c.kind = 'Community' RETURN c.id, c.name, c.metadata ORDER BY c.name",
        });
        if (cancelled) return;

        const rows = parseCypherRows(communityResult);
        if (rows.length === 0) {
          // MCP returned empty -- fallback to mock
          useMockFallback(setCommunities, setGraph);
          return;
        }

        // Step 2: Filter to significant communities (member_count > MIN_MEMBER_COUNT)
        const significant: CommunityMetaNode[] = [];
        for (const row of rows) {
          const meta = parseMetadata(row.metadata ?? row["c.metadata"]);
          const memberCount = meta.member_count ?? 0;
          if (memberCount <= MIN_MEMBER_COUNT) continue;

          significant.push({
            id: String(row.id ?? row["c.id"] ?? ""),
            name: String(row.name ?? row["c.name"] ?? ""),
            memberCount,
            intent: meta.intent ?? "",
            topSymbols: meta.top_symbols ?? [],
            directories: meta.directories ?? [],
          });
        }

        if (significant.length === 0) {
          // No significant communities found -- fallback
          useMockFallback(setCommunities, setGraph);
          return;
        }

        // Step 3: Fetch inter-community edge weights
        const edgeResult = await callTool("cypher", {
          query: `MATCH (a:CodeNode)-[e:CodeRelation]->(b:CodeNode), (a)-[r1:CodeRelation]->(c1:CodeNode), (b)-[r2:CodeRelation]->(c2:CodeNode) WHERE e.type IN ['CALLS', 'IMPORTS'] AND r1.type = 'MEMBER_OF' AND c1.kind = 'Community' AND r2.type = 'MEMBER_OF' AND c2.kind = 'Community' AND c1.id <> c2.id RETURN c1.id AS source, c2.id AS target, count(e) AS weight ORDER BY weight DESC LIMIT 1000`,
        });
        if (cancelled) return;

        const edgeRows = parseCypherRows(edgeResult);
        const interEdges: Array<{ source: string; target: string; weight: number }> = [];
        for (const row of edgeRows) {
          interEdges.push({
            source: String(row.source ?? ""),
            target: String(row.target ?? ""),
            weight: Number(row.weight ?? 1),
          });
        }

        // Step 4: Build the graphology Graph
        if (!cancelled) {
          const metaGraph = buildMetaGraph(significant, interEdges);
          setCommunities(significant);
          setGraph(metaGraph);
        }
      } catch {
        if (cancelled) return;
        // MCP not available -- use mock data
        useMockFallback(setCommunities, setGraph);
      } finally {
        if (!cancelled) setLoading(false);
      }
    }

    fetchMetaGraph();
    return () => {
      cancelled = true;
    };
  }, []);

  return { graph, communities, loading, error };
}

function useMockFallback(
  setCommunities: (c: CommunityMetaNode[]) => void,
  setGraph: (g: Graph) => void,
): void {
  const metaGraph = buildMetaGraph(MOCK_COMMUNITIES, MOCK_INTER_EDGES);
  setCommunities(MOCK_COMMUNITIES);
  setGraph(metaGraph);
}

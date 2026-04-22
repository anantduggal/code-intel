import { useEffect, useState, useCallback } from "react";
import type { GraphNode, GraphEdge } from "../types";
import { callTool } from "../mcp-client";
import { sessionCache } from "../utils/sessionCache";

/** Community color palette (kept for backward compatibility). */
export const COMMUNITY_COLORS = [
  "#e63946", "#f4a261", "#e9c46a", "#2a9d8f", "#58a6ff",
  "#bc6ff1", "#ff6b9d", "#06d6a0", "#ffd166", "#83c5be",
];

export interface UseGraphData {
  nodes: GraphNode[];
  edges: GraphEdge[];
  loading: boolean;
  error: string | null;
  totalCount: number | null;
  loadedCount: number;
  hasMore: boolean;
  loadMore: () => void;
}

/**
 * Extract the community index from a community ID like "community:3:Community".
 * Returns the numeric index (e.g., 3) for color mapping.
 */
export function communityIndex(communityId: string | undefined): number {
  if (!communityId) return 0;
  const parts = communityId.split(":");
  if (parts.length >= 2) {
    const idx = parseInt(parts[1], 10);
    if (!isNaN(idx)) return idx;
  }
  return 0;
}

// ---------------------------------------------------------------------------
// Mock data: 35 nodes across 4 clusters with realistic Python codebase names
// ---------------------------------------------------------------------------

const MOCK_NODES: GraphNode[] = [
  // Cluster 0: API handlers
  { id: "n0", name: "handle_request", kind: "Function", file_path: "example/services/api/handlers.py", community_id: "community:0:Community" },
  { id: "n1", name: "validate_input", kind: "Function", file_path: "example/services/api/validation.py", community_id: "community:0:Community" },
  { id: "n2", name: "send_response", kind: "Function", file_path: "example/services/api/response.py", community_id: "community:0:Community" },
  { id: "n3", name: "APIRouter", kind: "Class", file_path: "example/services/api/router.py", community_id: "community:0:Community" },
  { id: "n4", name: "parse_headers", kind: "Function", file_path: "example/services/api/utils.py", community_id: "community:0:Community" },
  { id: "n5", name: "rate_limiter", kind: "Function", file_path: "example/services/api/middleware.py", community_id: "community:0:Community" },
  { id: "n6", name: "auth_middleware", kind: "Function", file_path: "example/services/api/middleware.py", community_id: "community:0:Community" },
  { id: "n7", name: "error_handler", kind: "Function", file_path: "example/services/api/errors.py", community_id: "community:0:Community" },

  // Cluster 1: Invoice pipeline
  { id: "n8", name: "process_invoice", kind: "Function", file_path: "example/services/invoice/pipeline.py", community_id: "community:1:Community" },
  { id: "n9", name: "encode_frame", kind: "Function", file_path: "example/services/invoice/encoder.py", community_id: "community:1:Community" },
  { id: "n10", name: "merge_audio", kind: "Function", file_path: "lib/media_pipeline/merger.py", community_id: "community:1:Community" },
  { id: "n11", name: "InvoiceWorkflow", kind: "Class", file_path: "example/temporal/workflows/invoice.py", community_id: "community:1:Community" },
  { id: "n12", name: "transcode", kind: "Function", file_path: "example/services/invoice/transcode.py", community_id: "community:1:Community" },
  { id: "n13", name: "extract_keyframes", kind: "Function", file_path: "example/services/invoice/keyframes.py", community_id: "community:1:Community" },
  { id: "n14", name: "concat_segments", kind: "Function", file_path: "example/services/invoice/concat.py", community_id: "community:1:Community" },
  { id: "n15", name: "upload_result", kind: "Function", file_path: "example/services/invoice/upload.py", community_id: "community:1:Community" },
  { id: "n16", name: "normalize_audio", kind: "Function", file_path: "lib/media_pipeline/normalize.py", community_id: "community:1:Community" },

  // Cluster 2: Database layer
  { id: "n17", name: "SessionDAO", kind: "Class", file_path: "db/depot/daos/session.py", community_id: "community:2:Community" },
  { id: "n18", name: "query_builder", kind: "Function", file_path: "db/depot/query.py", community_id: "community:2:Community" },
  { id: "n19", name: "migrate_schema", kind: "Function", file_path: "db/depot/migration.py", community_id: "community:2:Community" },
  { id: "n20", name: "UserDAO", kind: "Class", file_path: "db/depot/daos/user.py", community_id: "community:2:Community" },
  { id: "n21", name: "session_scope", kind: "Function", file_path: "core/db/session.py", community_id: "community:2:Community" },
  { id: "n22", name: "BaseDAO", kind: "Class", file_path: "db/depot/base.py", community_id: "community:2:Community" },
  { id: "n23", name: "WidgetDAO", kind: "Class", file_path: "db/depot/daos/widget.py", community_id: "community:2:Community" },
  { id: "n24", name: "get_engine", kind: "Function", file_path: "core/db/engine.py", community_id: "community:2:Community" },

  // Cluster 3: Auth
  { id: "n25", name: "verify_token", kind: "Function", file_path: "example/services/auth/token.py", community_id: "community:3:Community" },
  { id: "n26", name: "create_session", kind: "Function", file_path: "example/services/auth/session.py", community_id: "community:3:Community" },
  { id: "n27", name: "check_permissions", kind: "Function", file_path: "example/services/auth/permissions.py", community_id: "community:3:Community" },
  { id: "n28", name: "hash_password", kind: "Function", file_path: "example/services/auth/crypto.py", community_id: "community:3:Community" },
  { id: "n29", name: "refresh_token", kind: "Function", file_path: "example/services/auth/token.py", community_id: "community:3:Community" },
  { id: "n30", name: "AuthMiddleware", kind: "Class", file_path: "example/services/auth/middleware.py", community_id: "community:3:Community" },

  // Cross-cutting nodes
  { id: "n31", name: "Config", kind: "Class", file_path: "core/config.py", community_id: "community:0:Community" },
  { id: "n32", name: "Logger", kind: "Class", file_path: "core/logging.py", community_id: "community:1:Community" },
  { id: "n33", name: "retry_policy", kind: "Function", file_path: "core/retry.py", community_id: "community:1:Community" },
  { id: "n34", name: "CacheClient", kind: "Class", file_path: "core/cache/client.py", community_id: "community:2:Community" },
];

const MOCK_EDGES: GraphEdge[] = [
  // API internal edges
  { source_id: "n3", target_id: "n0", type: "CALLS", confidence: 1.0 },
  { source_id: "n0", target_id: "n1", type: "CALLS", confidence: 1.0 },
  { source_id: "n0", target_id: "n2", type: "CALLS", confidence: 1.0 },
  { source_id: "n0", target_id: "n4", type: "CALLS", confidence: 0.9 },
  { source_id: "n3", target_id: "n6", type: "CALLS", confidence: 1.0 },
  { source_id: "n3", target_id: "n5", type: "CALLS", confidence: 0.8 },
  { source_id: "n0", target_id: "n7", type: "CALLS", confidence: 0.9 },

  // Invoice pipeline internal edges
  { source_id: "n11", target_id: "n8", type: "CALLS", confidence: 1.0 },
  { source_id: "n8", target_id: "n9", type: "CALLS", confidence: 1.0 },
  { source_id: "n8", target_id: "n10", type: "CALLS", confidence: 1.0 },
  { source_id: "n8", target_id: "n12", type: "CALLS", confidence: 0.9 },
  { source_id: "n8", target_id: "n13", type: "CALLS", confidence: 0.8 },
  { source_id: "n12", target_id: "n14", type: "CALLS", confidence: 0.9 },
  { source_id: "n14", target_id: "n15", type: "CALLS", confidence: 1.0 },
  { source_id: "n10", target_id: "n16", type: "CALLS", confidence: 1.0 },

  // DB internal edges
  { source_id: "n17", target_id: "n22", type: "EXTENDS", confidence: 1.0 },
  { source_id: "n20", target_id: "n22", type: "EXTENDS", confidence: 1.0 },
  { source_id: "n23", target_id: "n22", type: "EXTENDS", confidence: 1.0 },
  { source_id: "n17", target_id: "n18", type: "CALLS", confidence: 0.9 },
  { source_id: "n20", target_id: "n18", type: "CALLS", confidence: 0.9 },
  { source_id: "n17", target_id: "n21", type: "CALLS", confidence: 1.0 },
  { source_id: "n22", target_id: "n24", type: "CALLS", confidence: 1.0 },
  { source_id: "n22", target_id: "n34", type: "CALLS", confidence: 0.7 },

  // Auth internal edges
  { source_id: "n30", target_id: "n25", type: "CALLS", confidence: 1.0 },
  { source_id: "n30", target_id: "n27", type: "CALLS", confidence: 1.0 },
  { source_id: "n26", target_id: "n28", type: "CALLS", confidence: 1.0 },
  { source_id: "n25", target_id: "n29", type: "CALLS", confidence: 0.9 },

  // Cross-cluster edges
  { source_id: "n0", target_id: "n17", type: "CALLS", confidence: 0.8 },
  { source_id: "n6", target_id: "n25", type: "CALLS", confidence: 1.0 },
  { source_id: "n0", target_id: "n31", type: "USES_TYPE", confidence: 0.7 },
  { source_id: "n8", target_id: "n32", type: "CALLS", confidence: 0.6 },
  { source_id: "n11", target_id: "n33", type: "CALLS", confidence: 0.8 },
  { source_id: "n15", target_id: "n34", type: "CALLS", confidence: 0.7 },
  { source_id: "n26", target_id: "n20", type: "CALLS", confidence: 0.8 },
];

// ---------------------------------------------------------------------------
// MCP response parsers
// ---------------------------------------------------------------------------

function parseNodes(raw: unknown): GraphNode[] {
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
            return parsed.map((row: Record<string, unknown>) => ({
              id: String(row.id ?? row["s.id"] ?? ""),
              name: String(row.name ?? row["s.name"] ?? ""),
              kind: String(row.kind ?? row["s.kind"] ?? ""),
              file_path: String(row.file_path ?? row["s.file_path"] ?? ""),
              community_id: row.community_id
                ? String(row.community_id)
                : undefined,
              docstring: row.docstring
                ? String(row.docstring)
                : undefined,
            }));
          }
        } catch {
          // Not valid JSON
        }
      }
    }
  }
  return [];
}

function parseEdges(raw: unknown): GraphEdge[] {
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
            return parsed.map((row: Record<string, unknown>) => ({
              source_id: String(row.source_id ?? ""),
              target_id: String(row.target_id ?? ""),
              type: String(row.type ?? ""),
              confidence: Number(row.confidence ?? 1),
            }));
          }
        } catch {
          // Not valid JSON
        }
      }
    }
  }
  return [];
}

/**
 * Parse a single scalar value from a Cypher response (e.g., COUNT query).
 * Returns null if parsing fails.
 */
function parseSingleValue(raw: unknown, key: string): number | null {
  if (!raw || typeof raw !== "object") return null;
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
          if (Array.isArray(parsed) && parsed.length > 0) {
            const val = parsed[0][key];
            if (val !== undefined && val !== null) return Number(val);
          }
        } catch {
          // Not valid JSON
        }
      }
    }
  }
  return null;
}

// ---------------------------------------------------------------------------
// Edge fetching with chunked IN clauses
// ---------------------------------------------------------------------------

const EDGE_CHUNK_SIZE = 200;

/** Fetch edges between a set of node IDs, chunking to stay within Cypher limits. */
async function fetchEdgesForNodes(nodeIds: string[]): Promise<GraphEdge[]> {
  if (nodeIds.length === 0) return [];

  const allEdges: GraphEdge[] = [];

  // Chunk node IDs into groups of EDGE_CHUNK_SIZE
  for (let i = 0; i < nodeIds.length; i += EDGE_CHUNK_SIZE) {
    const chunk = nodeIds.slice(i, i + EDGE_CHUNK_SIZE);
    const idList = chunk.map((id) => `'${id}'`).join(",");
    // Fetch edges where BOTH source and target are in the full node set
    const allIdList = nodeIds.map((id) => `'${id}'`).join(",");

    const edgeQuery = `MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE a.id IN [${idList}] AND b.id IN [${allIdList}] AND r.type IN ['CALLS', 'IMPORTS', 'EXTENDS', 'IMPLEMENTS', 'USES_TYPE'] RETURN a.id AS source_id, b.id AS target_id, r.type AS type, r.confidence AS confidence`;

    const edgeResult = await callTool("cypher", { query: edgeQuery });
    const edges = parseEdges(edgeResult);
    allEdges.push(...edges);
  }

  // Deduplicate edges (chunks may overlap)
  const seen = new Set<string>();
  return allEdges.filter((e) => {
    const key = `${e.source_id}->${e.target_id}:${e.type}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

// ---------------------------------------------------------------------------
// Community membership JOIN helper
// ---------------------------------------------------------------------------

/** Fetch community_id for a set of node IDs via MEMBER_OF relationships. */
async function fetchCommunityMemberships(
  nodeIds: string[],
): Promise<Map<string, string>> {
  const memberMap = new Map<string, string>();
  if (nodeIds.length === 0) return memberMap;

  // Chunk to stay within Cypher limits
  for (let i = 0; i < nodeIds.length; i += EDGE_CHUNK_SIZE) {
    const chunk = nodeIds.slice(i, i + EDGE_CHUNK_SIZE);
    const idList = chunk.map((id) => `'${id}'`).join(",");
    const query = `MATCH (n:CodeNode)-[r:CodeRelation]->(c:CodeNode) WHERE r.type = 'MEMBER_OF' AND c.kind = 'Community' AND n.id IN [${idList}] RETURN n.id AS node_id, c.id AS community_id`;

    const result = await callTool("cypher", { query });
    if (result && typeof result === "object") {
      // parseNodes returns GraphNode[], but our query returns node_id/community_id.
      // Use the raw parser instead:
      const content = result as Record<string, unknown>;
      if (Array.isArray(content.content)) {
        for (const item of content.content) {
          if (
            typeof item === "object" &&
            item !== null &&
            "text" in item &&
            typeof (item as Record<string, string>).text === "string"
          ) {
            try {
              const parsed = JSON.parse((item as Record<string, string>).text);
              if (Array.isArray(parsed)) {
                for (const row of parsed) {
                  if (row.node_id && row.community_id) {
                    memberMap.set(String(row.node_id), String(row.community_id));
                  }
                }
              }
            } catch {
              // Not valid JSON
            }
          }
        }
      }
    }
  }

  return memberMap;
}

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

/**
 * Fetch graph nodes and edges for a single community or all communities.
 * Uses session cache for instant re-visits. Falls back to mock data when MCP is unavailable.
 *
 * Community detail views: top 100 nodes by degree.
 * "All" mode: top 500 nodes by degree to prevent browser freeze.
 */
export function useGraphData(communityId: string | null): UseGraphData {
  const [nodes, setNodes] = useState<GraphNode[]>([]);
  const [edges, setEdges] = useState<GraphEdge[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [totalCount, setTotalCount] = useState<number | null>(null);
  const [page, setPage] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const PAGE_SIZE = 200;

  // Reset pagination when switching communities
  useEffect(() => {
    setPage(0);
  }, [communityId]);

  useEffect(() => {
    let cancelled = false;

    async function fetchGraph() {
      if (page === 0) setLoading(true);
      setError(null);

      // Check session cache first (only for initial page load)
      if (communityId && page === 0) {
        const cached = sessionCache.getCommunityDetail(communityId);
        if (cached) {
          setNodes(cached.nodes);
          setEdges(cached.edges);
          setTotalCount(cached.totalCount ?? cached.nodes.length);
          setHasMore(cached.hasMore ?? false);
          setLoading(false);
          return;
        }
      }

      try {
        let nodeQuery: string;
        if (communityId) {
          // Top 100 by degree for community detail view
          nodeQuery = `MATCH (n:CodeNode)-[r:CodeRelation]->(c:CodeNode {id: '${communityId}'}) WHERE r.type = 'MEMBER_OF' AND n.kind IN ['Function', 'Class', 'Method', 'Endpoint', 'Workflow', 'Activity'] WITH n OPTIONAL MATCH (n)-[e:CodeRelation]-() WHERE e.type IN ['CALLS', 'IMPORTS', 'EXTENDS'] WITH n, count(e) AS degree RETURN n.id AS id, n.name AS name, n.kind AS kind, n.file_path AS file_path, n.docstring AS docstring, degree ORDER BY degree DESC SKIP ${page * PAGE_SIZE} LIMIT ${PAGE_SIZE}`;
        } else {
          // Top 500 for "all" mode to prevent browser freeze
          nodeQuery = `MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Class', 'Method', 'Endpoint', 'Workflow', 'Activity'] WITH n OPTIONAL MATCH (n)-[e:CodeRelation]-() WHERE e.type IN ['CALLS', 'IMPORTS', 'EXTENDS'] WITH n, count(e) AS degree RETURN n.id AS id, n.name AS name, n.kind AS kind, n.file_path AS file_path, n.docstring AS docstring, degree ORDER BY degree DESC SKIP ${page * PAGE_SIZE} LIMIT ${PAGE_SIZE}`;
        }

        const nodeResult = await callTool("cypher", { query: nodeQuery });
        if (cancelled) return;

        const fetchedNodes = parseNodes(nodeResult);
        if (fetchedNodes.length === 0 && page === 0) {
          // MCP returned empty on first page -- fall back to mock
          useMockData(communityId, setNodes, setEdges, setTotalCount);
          return;
        }

        // Fetch community memberships for the loaded nodes (populates community_id)
        const nodeIds = fetchedNodes.map((n) => n.id);
        const memberMap = await fetchCommunityMemberships(nodeIds);
        if (cancelled) return;

        // Merge community_id into nodes
        for (const node of fetchedNodes) {
          if (!node.community_id && memberMap.has(node.id)) {
            node.community_id = memberMap.get(node.id);
          }
        }

        // Fetch total count only on first page (for "N of M" display)
        let fetchedTotal: number | null = null;
        if (page === 0 && communityId) {
          const countQuery = `MATCH (n:CodeNode)-[r:CodeRelation]->(c:CodeNode {id: '${communityId}'}) WHERE r.type = 'MEMBER_OF' RETURN count(n) AS total`;
          const countResult = await callTool("cypher", { query: countQuery });
          if (cancelled) return;
          fetchedTotal = parseSingleValue(countResult, "total");
          setTotalCount(fetchedTotal);
        }

        // Accumulate nodes across pages (deduplicate by id)
        const mergedNodes = page === 0
          ? fetchedNodes
          : (() => {
              const existingIds = new Set(nodes.map((n) => n.id));
              return [...nodes, ...fetchedNodes.filter((n) => !existingIds.has(n.id))];
            })();

        // Fetch edges for ALL accumulated nodes (new nodes may connect to old ones)
        const allNodeIds = mergedNodes.map((n) => n.id);
        const fetchedEdges = await fetchEdgesForNodes(allNodeIds);
        if (cancelled) return;

        setNodes(mergedNodes);
        setEdges(fetchedEdges);
        const moreAvailable = fetchedNodes.length >= PAGE_SIZE;
        setHasMore(moreAvailable);

        // Cache community detail data for instant re-visits (page 0 only)
        if (communityId && page === 0) {
          sessionCache.setCommunityDetail(communityId, {
            nodes: mergedNodes,
            edges: fetchedEdges,
            totalCount: fetchedTotal,
            hasMore: moreAvailable,
          });
        }
      } catch {
        if (cancelled) return;
        // MCP not available -- use mock data
        useMockData(communityId, setNodes, setEdges, setTotalCount);
      } finally {
        if (!cancelled) setLoading(false);
      }
    }

    fetchGraph();
    return () => {
      cancelled = true;
    };
  }, [communityId, page]);

  const loadMore = useCallback(() => {
    setPage((p) => p + 1);
  }, []);

  return { nodes, edges, loading, error, totalCount, loadedCount: nodes.length, hasMore, loadMore };
}

function useMockData(
  communityId: string | null,
  setNodes: (nodes: GraphNode[]) => void,
  setEdges: (edges: GraphEdge[]) => void,
  setTotalCount: (count: number | null) => void,
) {
  let filteredNodes: GraphNode[];
  if (communityId) {
    filteredNodes = MOCK_NODES.filter((n) => n.community_id === communityId);
  } else {
    filteredNodes = MOCK_NODES;
  }

  const nodeIdSet = new Set(filteredNodes.map((n) => n.id));
  const filteredEdges = MOCK_EDGES.filter(
    (e) => nodeIdSet.has(e.source_id) && nodeIdSet.has(e.target_id),
  );

  setNodes(filteredNodes);
  setEdges(filteredEdges);
  setTotalCount(communityId ? filteredNodes.length : null);
}

// ---------------------------------------------------------------------------
// Exported function: fetchNodeNeighbors (for double-click expansion)
// ---------------------------------------------------------------------------

/**
 * Fetch the immediate neighbors of a node for inline graph expansion.
 * Uses session cache to avoid re-fetching previously expanded nodes.
 */
export async function fetchNodeNeighbors(
  nodeId: string,
): Promise<{ nodes: GraphNode[]; edges: GraphEdge[] }> {
  // Check session cache first
  const cached = sessionCache.getNeighborExpansion(nodeId);
  if (cached) return cached;

  try {
    // Fetch neighbors via Cypher
    const neighborQuery = `MATCH (n:CodeNode {id: '${nodeId}'})-[e:CodeRelation]-(neighbor:CodeNode) WHERE e.type IN ['CALLS', 'IMPORTS', 'EXTENDS', 'IMPLEMENTS', 'USES_TYPE'] AND neighbor.kind IN ['Function', 'Class', 'Method', 'Endpoint', 'Workflow', 'Activity'] RETURN DISTINCT neighbor.id AS id, neighbor.name AS name, neighbor.kind AS kind, neighbor.file_path AS file_path, neighbor.docstring AS docstring LIMIT 50`;

    const nodeResult = await callTool("cypher", { query: neighborQuery });
    const neighborNodes = parseNodes(nodeResult);

    // Fetch community memberships for neighbors
    const neighborIds = neighborNodes.map((n) => n.id);
    const memberMap = await fetchCommunityMemberships(neighborIds);
    for (const node of neighborNodes) {
      if (!node.community_id && memberMap.has(node.id)) {
        node.community_id = memberMap.get(node.id);
      }
    }

    // Fetch edges between the expanded node set (original + neighbors)
    const allIds = [nodeId, ...neighborIds];
    const neighborEdges = await fetchEdgesForNodes(allIds);

    const result = { nodes: neighborNodes, edges: neighborEdges };

    // Cache result for future use
    sessionCache.setNeighborExpansion(nodeId, result);
    return result;
  } catch {
    // MCP not available -- return empty
    return { nodes: [], edges: [] };
  }
}

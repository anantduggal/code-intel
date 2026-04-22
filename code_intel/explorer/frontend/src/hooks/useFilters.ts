import { useMemo } from "react";
import type { GraphNode, GraphEdge, FilterState } from "../types";

interface CommunityOption {
  id: string;
  name: string;
}

interface FilterOptions {
  communities: CommunityOption[];
  nodeKinds: string[];
  filePrefixes: string[];
  edgeTypes: string[];
}

interface UseFiltersResult {
  filteredNodes: GraphNode[];
  filteredEdges: GraphEdge[];
  filterOptions: FilterOptions;
}

/**
 * Parse a community ID like "community:3:Community" into a display name.
 * Returns "Community 3" or the raw ID if parsing fails.
 */
function communityDisplayName(communityId: string): string {
  const parts = communityId.split(":");
  if (parts.length >= 2) {
    const idx = parts[1];
    return `Community ${idx}`;
  }
  return communityId;
}

/**
 * Extract top-level directory prefixes from file paths.
 * Takes the first 2 path segments (e.g., "example/services" from "example/services/api/handlers.py").
 * Deduplicates, sorts, and limits to top 20.
 */
function extractFilePrefixes(nodes: GraphNode[]): string[] {
  const prefixes = new Set<string>();
  for (const node of nodes) {
    if (!node.file_path) continue;
    const segments = node.file_path.split("/");
    if (segments.length >= 2) {
      prefixes.add(`${segments[0]}/${segments[1]}`);
    } else if (segments.length === 1) {
      prefixes.add(segments[0]);
    }
  }
  return Array.from(prefixes).sort().slice(0, 20);
}

// Node kinds that are structural, not filterable by users
const STRUCTURAL_KINDS = new Set(["Community", "Process"]);

/**
 * Compute which nodes and edges to display based on active filters.
 *
 * Filters compose subtractively:
 * 1. Community: keep only nodes in the selected community
 * 2. Node kind: keep only nodes of the selected kind
 * 3. File prefix: keep only nodes whose file_path starts with the prefix
 * 4. Edge types: keep only edges of the selected types (nodes unaffected)
 *
 * After node filtering, edges are pruned to only those where both endpoints survive.
 *
 * Filter options are always derived from the FULL dataset, not the filtered subset.
 */
export function useFilters(
  allNodes: GraphNode[],
  allEdges: GraphEdge[],
  filters: FilterState,
): UseFiltersResult {
  // Compute filter options from full dataset (stable across filter changes)
  const filterOptions = useMemo<FilterOptions>(() => {
    // Communities
    const communityMap = new Map<string, CommunityOption>();
    for (const node of allNodes) {
      if (node.community_id && !communityMap.has(node.community_id)) {
        communityMap.set(node.community_id, {
          id: node.community_id,
          name: communityDisplayName(node.community_id),
        });
      }
    }
    const communities = Array.from(communityMap.values()).sort((a, b) =>
      a.name.localeCompare(b.name),
    );

    // Node kinds (excluding structural kinds)
    const kindSet = new Set<string>();
    for (const node of allNodes) {
      if (node.kind && !STRUCTURAL_KINDS.has(node.kind)) {
        kindSet.add(node.kind);
      }
    }
    const nodeKinds = Array.from(kindSet).sort();

    // File prefixes
    const filePrefixes = extractFilePrefixes(allNodes);

    // Edge types
    const edgeTypeSet = new Set<string>();
    for (const edge of allEdges) {
      if (edge.type) {
        edgeTypeSet.add(edge.type);
      }
    }
    const edgeTypes = Array.from(edgeTypeSet).sort();

    return { communities, nodeKinds, filePrefixes, edgeTypes };
  }, [allNodes, allEdges]);

  // Compute filtered nodes and edges
  const { filteredNodes, filteredEdges } = useMemo(() => {
    // Step 1: Filter nodes
    let nodes = allNodes;

    if (filters.community !== null) {
      nodes = nodes.filter((n) => n.community_id === filters.community);
    }

    if (filters.nodeKind !== null) {
      nodes = nodes.filter((n) => n.kind === filters.nodeKind);
    }

    if (filters.filePrefix !== null) {
      nodes = nodes.filter((n) => n.file_path.startsWith(filters.filePrefix!));
    }

    // Step 2: Build surviving node set for edge pruning
    const survivingNodeIds = new Set(nodes.map((n) => n.id));

    // Step 3: Filter edges -- both endpoints must survive AND edge type must match
    let edges = allEdges.filter(
      (e) => survivingNodeIds.has(e.source_id) && survivingNodeIds.has(e.target_id),
    );

    if (filters.edgeTypes.length > 0) {
      const allowedTypes = new Set(filters.edgeTypes);
      edges = edges.filter((e) => allowedTypes.has(e.type));
    }

    return { filteredNodes: nodes, filteredEdges: edges };
  }, [allNodes, allEdges, filters]);

  return { filteredNodes, filteredEdges, filterOptions };
}

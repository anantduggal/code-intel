// Shared TypeScript types for the code-intelligence explorer.

/** Community metadata stored as JSON in KuzuDB Community nodes. */
export interface CommunityMetadata {
  top_symbols: string[];
  directories: string[];
  decorator_patterns: string[];
  member_count: number;
  intent: string;
  directory_concentration: number;
}

/** Community node data from the graph database. */
export interface CommunityData {
  id: string;
  name: string;
  metadata: CommunityMetadata;
}

/** A graph node as returned by Cypher queries. */
export interface GraphNode {
  id: string;
  name: string;
  kind: string;
  file_path: string;
  community_id?: string;
  start_line?: number;
  end_line?: number;
  docstring?: string;
}

/** A graph edge as returned by Cypher queries. */
export interface GraphEdge {
  source_id: string;
  target_id: string;
  type: string;
  confidence: number;
}

/** A search result from the MCP query tool. */
export interface SearchResult {
  node_id: string;
  name: string;
  kind: string;
  file_path: string;
  score: number;
  snippet?: string;
}

/** Discriminated union for app navigation state. */
export type View =
  | { kind: "landing" }
  | { kind: "community"; communityId: string }
  | { kind: "all" }
  | { kind: "search"; nodeId: string }
  | { kind: "process"; processId: string; processName: string };

/** Active filter state for graph display. */
export interface FilterState {
  community: string | null;
  nodeKind: string | null;
  filePrefix: string | null;
  edgeTypes: string[];
}

/** Default (no-op) filter state. */
export const DEFAULT_FILTER_STATE: FilterState = {
  community: null,
  nodeKind: null,
  filePrefix: null,
  edgeTypes: [],
};

/** A related node shown in the detail panel. */
export interface RelatedNode {
  id: string;
  name: string;
  kind: string;
  file_path: string;
  confidence?: number;
  edgeType?: string;
}

/** A reference to a process (execution flow). */
export interface ProcessRef {
  id: string;
  name: string;
}

/** A coupling entry between two files. */
export interface CouplingEntry {
  fileId: string;
  fileName: string;
  score: number;
  coChangeCount: number;
}

/** Full context for a selected node in the detail panel. */
export interface NodeContext {
  callers: RelatedNode[];
  callees: RelatedNode[];
  processes: ProcessRef[];
  community: { id: string; name: string } | null;
  types: RelatedNode[];
  heritage: { extends: RelatedNode[]; implements: RelatedNode[] };
  deadCode: { isDead: boolean; reason: string | null };
  coupling: CouplingEntry[];
}

/** Breadcrumb trail item for hierarchical navigation. */
export interface BreadcrumbItem {
  label: string;
  level: NavigationLevel;
}

/** Navigation hierarchy levels. */
export type NavigationLevel =
  | { kind: "root" }
  | { kind: "community"; communityId: string }
  | { kind: "node"; nodeId: string; communityId: string };

/** A community rendered as a meta-node in the community map. */
export interface CommunityMetaNode {
  id: string;
  name: string;
  memberCount: number;
  intent: string;
  topSymbols: string[];
  directories: string[];
}

/** Inter-community edge with weight. */
export interface InterCommunityEdge {
  sourceId: string;
  targetId: string;
  weight: number;
}
